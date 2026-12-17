"""Master sheet data rows have uniform formatting and gap-free conditional formatting."""

from copy import copy
from pathlib import Path
import sys

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from generate_dmp_ws import _consolidate_master_column_b_cf, write_dmp_xlsx
from parse_dmp_worksheet import DMPDesign, RSP, ZoneInfo

TEMPLATE = ROOT / "DMP Installation Worksheet_template_blank.xlsx"
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason="Worksheet template unavailable")


def test_master_rows_have_uniform_style_and_default_height(tmp_path):
    # Populate RSP 1 (rows 2-17), RSP 2 (rows 18-33, covering the blank template's
    # Calibri 11pt / #EBF1DE / #C4D79B / ht=15 defect on rows 18-31), plus an
    # appended LX edge zone (Z599 -> row 482).
    rsps = [
        RSP(1, "DATA ROOM", list(range(501, 517)), "714-16"),
        RSP(2, "WORKROOM", list(range(517, 533)), "714-16"),
    ]
    zones = [
        ZoneInfo(
            z,
            "SPARE" if z in (514, 530) else f"ROOM {z}",
            "Supervisory" if z in (515, 516, 531, 532) else "Spare" if z in (514, 530) else "Motion",
            1,
        )
        for rsp in rsps
        for z in rsp.zones
    ]
    zones.append(ZoneInfo(599, "EDGE ZONE", "Motion", 1))
    output = tmp_path / "uniform-master.xlsx"
    write_dmp_xlsx(DMPDesign(rsps=rsps, zones=zones), TEMPLATE, output)

    wb = openpyxl.load_workbook(output)
    tpl = openpyxl.load_workbook(TEMPLATE)
    try:
        master = wb["Master"]
        expected_styles = [copy(tpl["Master"].cell(481, col)._style) for col in (1, 2)]

        # Header row stays intact.
        assert master["A1"].value == "ZONE #"
        assert master["B1"].value == "ZONE DESCRIPTION"
        assert master["A1"].font.name == "Arial"
        assert master["B1"].font.name == "Arial"

        # Every data row (including rows 18-31 and appended row 482) uses the
        # single canonical Arial 10pt centered style with no hardcoded fill,
        # border, or custom row height so TableStyleMedium7 bands cleanly.
        assert master.max_row == 482
        for row in range(2, master.max_row + 1):
            rd = master.row_dimensions[row]
            assert rd.height is None, f"Row {row} has unexpected height {rd.height}"
            assert not rd.customHeight, f"Row {row} has customHeight set"
            for col in (1, 2):
                cell = master.cell(row, col)
                assert cell._style == expected_styles[col - 1], f"Cell ({row}, {col}) style mismatch"
                assert cell.font.name == "Arial"
                assert cell.font.size == 10
                assert cell.fill.fill_type is None
                assert cell.border.left.style is None
                assert cell.border.right.style is None
                assert cell.border.top.style is None
                assert cell.border.bottom.style is None
                assert cell.alignment.horizontal == "center"
                assert cell.alignment.vertical == "center"
    finally:
        tpl.close()
        wb.close()


def test_master_column_b_conditional_formatting_has_no_gaps(tmp_path):
    # Place an 8-port expander so a supervisory zone lands inside the old B18:B31 gap
    # and another inside the old B56 gap.
    rsps = [
        RSP(1, "ROOM 1", list(range(501, 517)), "714-16"),
        RSP(2, "ROOM 2", list(range(517, 525)), "714-8"),  # Z523/Z524 -> rows 24-25
    ]
    zones = [
        ZoneInfo(
            z,
            f"ROOM {z}",
            "Supervisory" if z in (515, 516, 523, 524) else "Motion",
            1,
        )
        for rsp in rsps
        for z in rsp.zones
    ]
    output = tmp_path / "cf-master.xlsx"
    write_dmp_xlsx(DMPDesign(rsps=rsps, zones=zones), TEMPLATE, output)

    wb = openpyxl.load_workbook(output)
    try:
        master = wb["Master"]
        col_a_cfs = [cf for cf in master.conditional_formatting if str(cf.sqref).startswith("A")]
        col_b_cfs = [cf for cf in master.conditional_formatting if str(cf.sqref).startswith("B")]

        # Column A's 12 supervisory cadence rules remain intact with original dxfIds.
        assert len(col_a_cfs) == 1
        assert str(col_a_cfs[0].sqref) == "A2:A481"
        assert len(col_a_cfs[0].rules) == 12
        assert {rule.dxfId for rule in col_a_cfs[0].rules} == set(range(8, 20))

        # Column B is consolidated into one contiguous range covering all data rows.
        assert len(col_b_cfs) == 1
        col_b_cf = col_b_cfs[0]
        assert str(col_b_cf.sqref) == "B2:B1048576"
        for coord in ("B2", "B18", "B24", "B25", "B31", "B56", "B481", "B482"):
            assert coord in col_b_cf.sqref, f"{coord} missing from Column B conditional formatting"

        rules_by_text = {rule.text: rule for rule in col_b_cf.rules}
        assert set(rules_by_text) == {"A/C LOSS", "BATT. TRBL"}
        for text, rule in rules_by_text.items():
            assert rule.type == "containsText"
            assert rule.dxfId in (2, 3)
            assert rule.formula == [f'NOT(ISERROR(SEARCH("{text}",B2)))']
    finally:
        wb.close()


def test_consolidate_master_column_b_cf_merges_fragments_and_rebases_formulas():
    blocks = [
        '<conditionalFormatting sqref="A2:A481"><cfRule type="endsWith" dxfId="19" priority="51" operator="endsWith" text="15"><formula>RIGHT(A2,LEN("15"))="15"</formula></cfRule></conditionalFormatting>',
        '<conditionalFormatting sqref="B1:B17"><cfRule type="containsText" dxfId="7" priority="49" operator="containsText" text="BATT. TRBL"><formula>NOT(ISERROR(SEARCH("BATT. TRBL",B1)))</formula></cfRule><cfRule type="containsText" dxfId="6" priority="50" operator="containsText" text="A/C LOSS"><formula>NOT(ISERROR(SEARCH("A/C LOSS",B1)))</formula></cfRule></conditionalFormatting>',
        '<conditionalFormatting sqref="B57:B481"><cfRule type="containsText" dxfId="3" priority="1" operator="containsText" text="BATT. TRBL"><formula>NOT(ISERROR(SEARCH("BATT. TRBL",B57)))</formula></cfRule><cfRule type="containsText" dxfId="2" priority="2" operator="containsText" text="A/C LOSS"><formula>NOT(ISERROR(SEARCH("A/C LOSS",B57)))</formula></cfRule></conditionalFormatting>',
        '<conditionalFormatting sqref="B482:B1048576"><cfRule type="containsText" dxfId="1" priority="75" operator="containsText" text="BATT. TRBL"><formula>NOT(ISERROR(SEARCH("BATT. TRBL",B482)))</formula></cfRule><cfRule type="containsText" dxfId="0" priority="76" operator="containsText" text="A/C LOSS"><formula>NOT(ISERROR(SEARCH("A/C LOSS",B482)))</formula></cfRule></conditionalFormatting>',
    ]
    merged = _consolidate_master_column_b_cf(blocks)
    assert len(merged) == 2
    assert merged[0] == blocks[0]
    assert merged[1] == (
        '<conditionalFormatting sqref="B2:B1048576">'
        '<cfRule type="containsText" dxfId="3" priority="1" operator="containsText" text="BATT. TRBL">'
        '<formula>NOT(ISERROR(SEARCH("BATT. TRBL",B2)))</formula></cfRule>'
        '<cfRule type="containsText" dxfId="2" priority="2" operator="containsText" text="A/C LOSS">'
        '<formula>NOT(ISERROR(SEARCH("A/C LOSS",B2)))</formula></cfRule>'
        '</conditionalFormatting>'
    )
