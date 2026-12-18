"""Installed RSP zones stay in the editable zone list when Master leaves them blank.

A technician's worksheet can define an expander (its 16/8-point range on the
'DMP 714 Exp Mod' sheet) while the Master sheet's description cells for that
range are blank — e.g. rooms were moved to another block and the old range was
cleared. Parsing Master truthfully skips blank rows for the door chart, but the
editor must still materialize every installed point so the ZONES tab shows the
whole expander and exports write its rows.

Run: pytest tests/test_rsp_zone_pickup.py
"""
from pathlib import Path
import sys

import openpyxl

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from parse_dmp_worksheet import parse_dmp_worksheet  # noqa: E402
from session import ensure_editable_zones, normalize_zone_descriptions  # noqa: E402


def _workbook_with_blank_rsp8(path: Path) -> Path:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    master = wb.create_sheet("Master")
    master["A1"] = "ZONE #"
    master["B1"] = "ZONE DESCRIPTION"
    # RSP 1: described normally (501-516) so only RSP 8's range is blank.
    for offset, zone in enumerate(range(501, 517)):
        row = 2 + offset
        master.cell(row, 1, f"Z{zone}")
        if zone == 501:
            master.cell(row, 2, "OT SPEECH")
        elif zone in (515, 516):
            master.cell(row, 2, f"PS-1: {'A/C LOSS' if zone == 515 else 'BATT. TRBL'}")
        else:
            master.cell(row, 2, "SPARE")
    # RSP 8: zone labels exist, descriptions are blank (Van Gogh rev2A shape).
    for offset, zone in enumerate(range(649, 665)):
        master.cell(100 + offset, 1, f"Z{zone}")

    exp = wb.create_sheet("DMP 714 Exp Mod")
    exp["A3"], exp["C3"], exp["D3"] = "DMP 714- * NUMBER", "POINTS", "LOCATION OF BOARD"
    exp["A4"], exp["B4"], exp["C4"], exp["D4"] = (
        "DMP 714-16 #", 1, "501 - 516", "BUILDING 1 1ST FLR DATA ROOM")
    exp["A5"], exp["B5"], exp["C5"], exp["D5"] = (
        "DMP 714-16 #", 8, "649 - 664", "BUILDING 2 1ST FLR WORK ROOM")

    wb.save(path)
    return path


def test_parse_keeps_master_truth_and_editor_materializes_installed_rsp8(tmp_path):
    design = parse_dmp_worksheet(_workbook_with_blank_rsp8(tmp_path / "rev2a.xlsx"))

    # Master truth for the door chart: blank descriptions are not invented as
    # described zones; Z649-Z664 are absent until the editor materializes them.
    assert sorted(z.number for z in design.master_zones) == list(range(501, 517))
    assert [r.number for r in design.rsps] == [1, 8]
    assert design.rsps[1].zones == list(range(649, 665))

    # Editor entry (app._enter_editor): make zones editable, then normalize.
    ensure_editable_zones(design)
    normalize_zone_descriptions(design)

    by_num = {z.number: z for z in design.zones}
    assert sorted(by_num) == list(range(501, 517)) + list(range(649, 665))
    assert by_num[501].location == "OT SPEECH"
    # Master truth: Z649-Z664 are blank on Master, so the editor rows stay blank
    # (FILL IN) instead of inventing SPARE / PS-8 labels. Device types follow the
    # expander's physical layout, last two points supervisory.
    for number in range(649, 663):
        assert by_num[number].location == ""
        assert by_num[number].device_type == "Motion"
    assert by_num[663].location == "" and by_num[663].device_type == "Supervisory"
    assert by_num[664].location == "" and by_num[664].device_type == "Supervisory"

    # The Zones tab's EXP# column derives ownership from the RSP ranges.
    expander = {n: r.number for r in design.rsps for n in r.zones}
    assert {expander[n] for n in range(649, 665)} == {8}


def test_ensure_editable_zones_fills_gap_inside_an_installed_range(tmp_path):
    """A missing point in the middle of an installed range is restored as a blank
    row (not dropped, not renamed to SPARE) while described neighbours keep text."""
    path = tmp_path / "gap.xlsx"
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    master = wb.create_sheet("Master")
    master["A1"], master["B1"] = "ZONE #", "ZONE DESCRIPTION"
    for offset, zone in enumerate(range(501, 517)):
        if zone == 510:
            continue  # Master row left blank
        row = 2 + offset
        master.cell(row, 1, f"Z{zone}")
        if zone == 515:
            master.cell(row, 2, "PS-1: A/C LOSS")
        elif zone == 516:
            master.cell(row, 2, "PS-1: BATT. TRBL")
        else:
            master.cell(row, 2, f"ROOM {zone}")
    exp = wb.create_sheet("DMP 714 Exp Mod")
    exp["A3"] = "DMP 714- * NUMBER"
    exp["A4"], exp["B4"], exp["C4"], exp["D4"] = (
        "DMP 714-16 #", 1, "501 - 516", "BUILDING 1")
    wb.save(path)

    design = parse_dmp_worksheet(path)
    ensure_editable_zones(design)
    normalize_zone_descriptions(design)
    by_num = {z.number: z for z in design.zones}
    assert sorted(by_num) == list(range(501, 517))
    assert by_num[510].location == "" and by_num[510].device_type == "Motion"
    assert by_num[509].location == "ROOM 509"
    assert by_num[515].location == "PS-1: A/C LOSS"


def test_master_ps_labels_stay_where_the_master_sheet_puts_them(tmp_path):
    """Van Gogh rev2A shape: Master's PS-N pair labels are shifted (PS-6 sits on
    the previous expander's last two points) and the last expander's range is
    blank. The editor zones must mirror Master descriptions exactly instead of
    renumbering the PS labels positionally or filling blanks with SPARE."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    master = wb.create_sheet("Master")
    master["A1"], master["B1"] = "ZONE #", "ZONE DESCRIPTION"
    row = 2
    rsp_ranges = [(601, 616), (617, 632), (633, 648), (649, 664)]
    for rsp_index, (start, end) in enumerate(rsp_ranges):
        moved_ps = 6 + rsp_index     # PS-6 on 615/616, PS-7 on 631/632, ...
        for zone in range(start, end + 1):
            master.cell(row, 1, f"Z{zone}")
            if rsp_index == 3:
                pass  # Z649-Z664: Master leaves every description blank.
            elif zone == end - 1:
                master.cell(row, 2, f"PS-{moved_ps}: A/C LOSS")
            elif zone == end:
                master.cell(row, 2, f"PS-{moved_ps}: BATT. TRBL")
            else:
                master.cell(row, 2, f"ROOM {zone}")
            row += 1
    exp = wb.create_sheet("DMP 714 Exp Mod")
    exp["A3"], exp["C3"], exp["D3"] = "DMP 714- * NUMBER", "POINTS", "LOCATION OF BOARD"
    for i, rsp_num in enumerate((5, 6, 7, 8)):
        start, end = rsp_ranges[i]
        exp.cell(4 + i, 1, "DMP 714-16 #")
        exp.cell(4 + i, 2, rsp_num)
        exp.cell(4 + i, 3, f"{start} - {end}")
        exp.cell(4 + i, 4, f"BUILDING {i + 1}")
    path = tmp_path / "shifted-ps.xlsx"
    wb.save(path)

    design = parse_dmp_worksheet(path)
    ensure_editable_zones(design)
    normalize_zone_descriptions(design)
    by_num = {z.number: z for z in design.zones}
    assert by_num[615].location == "PS-6: A/C LOSS"
    assert by_num[616].location == "PS-6: BATT. TRBL"
    assert by_num[631].location == "PS-7: A/C LOSS"
    assert by_num[632].location == "PS-7: BATT. TRBL"
    assert by_num[647].location == "PS-8: A/C LOSS"
    assert by_num[648].location == "PS-8: BATT. TRBL"
    for number in range(649, 665):
        assert number in by_num
        assert by_num[number].location == ""
    # A later sync (any edit) keeps the Master descriptions verbatim too.
    from session import sync_master_zones
    sync_master_zones(design)
    master_desc = {z.number: z.description for z in design.master_zones}
    assert master_desc[615] == "PS-6: A/C LOSS"
    assert master_desc[647] == "PS-8: A/C LOSS"
    assert master_desc[649] == ""
    assert design.master_zones_source == "master"


def test_partially_evaluated_workbook_keeps_master_text(tmp_path):
    """A workbook where only some Point Info sheets were evaluated leaves Master as
    the only source for the rest. Those rows must keep the Master description
    verbatim (Master is the source of truth, not a positional PS label)."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    master = wb.create_sheet("Master")
    master["A1"], master["B1"] = "ZONE #", "ZONE DESCRIPTION"
    for offset, zone in enumerate(range(501, 533)):
        master.cell(2 + offset, 1, f"Z{zone}")
        master.cell(2 + offset, 2, f"ROOM {zone}")
    exp = wb.create_sheet("DMP 714 Exp Mod")
    exp["A3"] = "DMP 714- * NUMBER"
    exp["A4"], exp["B4"], exp["C4"], exp["D4"] = "DMP 714-16 #", 1, "501 - 516", "BUILDING 1"
    exp["A5"], exp["B5"], exp["C5"], exp["D5"] = "DMP 714-16 #", 2, "517 - 532", "BUILDING 2"
    evaluated = wb.create_sheet("DMP 714-16 Point Info (1)")
    evaluated["A3"], evaluated["B3"] = "DMP POINTS", "LOCATION OF DEVICES"
    for offset, zone in enumerate(range(501, 517)):
        evaluated.cell(4 + offset, 1, str(zone))
        evaluated.cell(4 + offset, 2, f"ROOM {zone}")
    formula = wb.create_sheet("DMP 714-16 Point Info (2)")
    formula["A3"], formula["B3"] = "DMP POINTS", "LOCATION OF DEVICES"
    for offset, zone in enumerate(range(517, 533)):
        formula.cell(4 + offset, 1, f"=Master!A{18 + offset}")
        formula.cell(4 + offset, 2, f"=Master!B{18 + offset}")
    path = tmp_path / "partial.xlsx"
    wb.save(path)

    design = parse_dmp_worksheet(path)
    assert design.zones == []
    ensure_editable_zones(design)
    normalize_zone_descriptions(design)
    by_num = {z.number: z for z in design.zones}
    assert sorted(by_num) == list(range(501, 533))
    assert by_num[520].location == "ROOM 520" and by_num[520].device_type == "Motion"
    # Master is the source of truth: rows whose Master cell is a room name stay
    # that room name, even on the last two physical points of an expander.
    assert by_num[531].location == "ROOM 531"
    assert by_num[532].location == "ROOM 532"
