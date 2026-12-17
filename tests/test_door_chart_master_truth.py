"""Door chart generation follows the Master sheet as the source of truth.

Master-described zones outside the worksheet's module point ranges become an extra
block after the RSP they continue, and an RSP whose Master range is blank is shown
as no block at all (rather than an empty one).

Run: pytest tests/test_door_chart_master_truth.py
"""
from pathlib import Path
import re
import sys

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from parse_dmp_worksheet import DMPDesign, RSP, Zone  # noqa: E402
from inject_door_chart import inject, zone_to_master_row  # noqa: E402

DOOR_CHART_TEMPLATE = REPO_ROOT / "door_chart_template_blank.xlsx"
pytestmark = pytest.mark.skipif(not DOOR_CHART_TEMPLATE.exists(),
                                reason="door chart template fixture not present")


def _shifted_master_design():
    """Van Gogh-style shift: RSP 8's range is blank in Master, and the Z565–Z580
    rooms/PS-4 rows sit outside every RSP's worksheet point range."""
    design = DMPDesign()
    design.site_info.school_name = "SHIFTED MASTER SCHOOL"
    ranges = {
        1: range(501, 517), 2: range(517, 533), 3: range(533, 549),
        4: range(549, 565), 5: range(601, 617), 6: range(617, 633),
        7: range(633, 649), 8: range(649, 665),
    }
    for number, zones in ranges.items():
        design.rsps.append(RSP(number=number, location=f"BUILDING {number}",
                               zones=list(zones)))
        if number == 8:
            continue  # Master has no descriptions left in RSP 8's range
        for offset, n in enumerate(zones):
            ac, batt = offset == len(zones) - 2, offset == len(zones) - 1
            design.master_zones.append(Zone(
                n,
                f"PS-{number}: A/C LOSS" if ac else
                f"PS-{number}: BATT. TRBL" if batt else
                ("SPARE" if offset >= 10 else f"ROOM {n}"),
                number, is_spare=not (ac or batt) and offset >= 10,
                is_ps_ac=ac, is_ps_batt=batt,
            ))
    # Rooms + PS-4 rows shifted into Z565–Z580 (Z574–Z578 are blank in Master).
    for n in range(565, 574):
        design.master_zones.append(Zone(n, f"EXTRA ROOM {n}", rsp_number=None))
    design.master_zones.append(Zone(579, "PS-4: A/C LOSS", rsp_number=4,
                                    is_ps_ac=True))
    design.master_zones.append(Zone(580, "PS-4: BATT. TRBL", rsp_number=4,
                                    is_ps_batt=True))
    return design


def _header_refs(ws, col):
    pat = re.compile(r"=Master!%s(\d+)$" % col)
    return sorted((c.row, c.column, int(m.group(1))) for row in ws.iter_rows()
                  for c in row if isinstance(c.value, str)
                  and (m := pat.match(c.value)))


def test_extra_block_follows_rsp4_and_empty_rsp8_is_omitted(tmp_path):
    out = tmp_path / "master-truth-chart.xlsx"
    inject(DOOR_CHART_TEMPLATE, _shifted_master_design(), out)
    wb = openpyxl.load_workbook(out, data_only=False)
    try:
        rsps_tab = wb["RSPs"]
        headers = _header_refs(rsps_tab, "C")
        assert [ref for _, _, ref in headers] == [
            zone_to_master_row(501), zone_to_master_row(517),
            zone_to_master_row(533), zone_to_master_row(549),
            zone_to_master_row(565), zone_to_master_row(601),
            zone_to_master_row(617), zone_to_master_row(633),
        ]
        # Extra block covers Z565–Z580 in order (blank points included).
        extra_header_row, extra_col, _ = headers[4]
        data_col = openpyxl.utils.get_column_letter(extra_col + 1)
        zone_refs = [rsps_tab[f"{data_col}{extra_header_row + 3 + k}"].value
                     for k in range(16)]
        assert zone_refs == [f"=Master!A{zone_to_master_row(n)}"
                             for n in range(565, 581)]

        master = wb["Master"]
        assert master["A131"].value == "Z565"
        assert master["B131"].value == "EXTRA ROOM 565"
        assert "RSP 4 (continued)" in master["D131"].value
        assert master["A140"].value == "Z574"
        assert master["B140"].value is None
        assert master["A145"].value == "Z579"
        assert "Power Supply #4 (continued)" in master["C145"].value
        assert master["A215"].value is None  # RSP 8's Z649 row omitted

        terminal = wb["Terminal Cans"]
        tc_refs = [ref for _, _, ref in _header_refs(terminal, "D")]
        assert zone_to_master_row(565) in tc_refs
        assert zone_to_master_row(649) not in tc_refs
        assert len(tc_refs) == 8
        extra_tc = next(c for row in terminal.iter_rows() for c in row
                        if isinstance(c.value, str)
                        and c.value == f"=Master!D{zone_to_master_row(565)}")
        assert terminal.cell(extra_tc.row + 18, extra_tc.column).value == "AUX POWER"
        assert terminal.cell(extra_tc.row + 18, extra_tc.column + 1).value == "PS4"

        ps = wb["Power Supplies"]
        assert ps["B31"].value == f"=Master!C{zone_to_master_row(579)}"
        assert ps["C33"].value == (
            f'="RSP-4 (continued) "&Master!A{zone_to_master_row(579)}')
        assert ps["C34"].value == (
            f'="RSP-4 (continued) "&Master!A{zone_to_master_row(580)}')
        assert ps["E31"].value == f"=Master!C{zone_to_master_row(615)}"
    finally:
        wb.close()


def _rsp_tab_zone_refs(ws):
    """Every zone number the RSPs tab references, in presentation order."""
    refs = []
    for row in ws.iter_rows():
        for cell in row:
            if cell.data_type == "f" and re.fullmatch(r"=Master!A\d+", cell.value or ""):
                refs.append(int(cell.value[len("=Master!A"):]))
    return refs


def test_extra_block_does_not_overlap_the_next_rsp(tmp_path):
    """A described zone in an unused gap must not drag the extra block across the next
    panel's range and print those rows twice."""
    design = DMPDesign()
    for number, zones in ((4, range(549, 565)), (5, range(601, 605))):
        design.rsps.append(RSP(number=number, location=f"BUILDING {number}",
                               zones=list(zones)))
    for n in list(range(549, 565)) + list(range(601, 605)):
        design.master_zones.append(Zone(n, f"ROOM {n}", None))
    design.master_zones.append(Zone(597, "GAP ROOM", None))
    design.master_zones.append(Zone(605, "AFTER ROOM", None))

    out = tmp_path / "overlap-chart.xlsx"
    inject(DOOR_CHART_TEMPLATE, design, out)
    wb = openpyxl.load_workbook(out)
    try:
        refs = _rsp_tab_zone_refs(wb["RSPs"])
        for n in range(601, 605):
            assert refs.count(zone_to_master_row(n)) == 1, f"Z{n} printed twice"
        assert zone_to_master_row(597) in refs
        assert zone_to_master_row(605) in refs
        assert len(refs) == len(set(refs))
    finally:
        wb.close()


def test_out_of_range_zone_is_warned_not_written_as_row_zero(tmp_path):
    design = _shifted_master_design()
    design.master_zones.append(Zone(1000, "BEYOND THE MAP", None))
    out = tmp_path / "out-of-range-chart.xlsx"
    warnings = inject(DOOR_CHART_TEMPLATE, design, out)
    assert any("Z1000" in w for w in warnings)
    wb = openpyxl.load_workbook(out)
    try:
        for row in wb["RSPs"].iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    assert not re.search(r"Master![A-Z]+0\b", cell.value)
    finally:
        wb.close()


def test_out_of_range_zone_owned_by_an_rsp_is_warned(tmp_path):
    """An RSP that owns a zone above Z999 drops it from its own block, so the warning
    must be built from the RSP ranges as well as the Master descriptions."""
    design = DMPDesign()
    design.site_info.school_name = "EDGE ADDRESS SCHOOL"
    design.rsps.append(RSP(number=1, location="BUILDING 1", zones=[501, 1000]))
    design.master_zones.append(Zone(501, "ROOM 501", 1))
    design.master_zones.append(Zone(1000, "BEYOND THE MAP", 1))
    out = tmp_path / "owned-out-of-range-chart.xlsx"
    warnings = inject(DOOR_CHART_TEMPLATE, design, out)
    assert any("Z1000" in w for w in warnings)
    wb = openpyxl.load_workbook(out)
    try:
        refs = _rsp_tab_zone_refs(wb["RSPs"])
        assert zone_to_master_row(501) in refs
        for row in wb["RSPs"].iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    assert not re.search(r"Master![A-Z]+0\b", cell.value)
    finally:
        wb.close()


def test_out_of_range_zone_is_warned_without_any_master_rows(tmp_path):
    """The legacy no-Master path filters out-of-range zones too; it must warn as well."""
    design = DMPDesign()
    design.site_info.school_name = "LEGACY SCHOOL"
    design.rsps.append(RSP(number=1, location="BUILDING 1", zones=[501, 502, 1000]))
    out = tmp_path / "legacy-out-of-range-chart.xlsx"
    warnings = inject(DOOR_CHART_TEMPLATE, design, out)
    assert any("Z1000" in w for w in warnings)


def test_block_slot_overflow_is_warned(tmp_path):
    design = DMPDesign()
    for number in range(1, 29):  # one described zone each -> 28 blocks
        zone = 500 + number
        design.rsps.append(RSP(number=number, location=f"BUILDING {number}", zones=[zone]))
        design.master_zones.append(Zone(zone, f"ROOM {zone}", number))
    out = tmp_path / "overflow-chart.xlsx"
    warnings = inject(DOOR_CHART_TEMPLATE, design, out)
    assert any("28 chart blocks" in w and "holds 27" in w for w in warnings)
