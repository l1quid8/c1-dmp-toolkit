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
    for number in range(649, 663):
        assert by_num[number].location == "SPARE"
        assert by_num[number].device_type == "Spare"
    assert by_num[663].location == "PS-8: A/C LOSS"
    assert by_num[663].device_type == "Supervisory"
    assert by_num[664].location == "PS-8: BATT. TRBL"
    assert by_num[664].device_type == "Supervisory"

    # The Zones tab's EXP# column derives ownership from the RSP ranges.
    expander = {n: r.number for r in design.rsps for n in r.zones}
    assert {expander[n] for n in range(649, 665)} == {8}


def test_ensure_editable_zones_fills_gap_inside_an_installed_range(tmp_path):
    """A missing point in the middle of an installed range is restored as SPARE
    (not dropped) while described neighbours keep their text."""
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
    assert by_num[510].location == "SPARE" and by_num[510].device_type == "Spare"
    assert by_num[509].location == "ROOM 509"
    assert by_num[515].location == "PS-1: A/C LOSS"


def test_partially_evaluated_workbook_keeps_master_text(tmp_path):
    """A workbook where only some Point Info sheets were evaluated leaves Master as
    the only source for the rest. Those rows must not be flattened to SPARE, and the
    paired power supply's two points stay positional."""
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
    assert by_num[531].location == "PS-2: A/C LOSS"
    assert by_num[532].location == "PS-2: BATT. TRBL"
