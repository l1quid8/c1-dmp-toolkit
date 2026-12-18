"""Master descriptions come from project data, never template example labels."""

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from generate_dmp_ws import write_dmp_xlsx
from parse_dmp_worksheet import DMPDesign, RSP, Zone, ZoneInfo, parse_dmp_worksheet

TEMPLATE = ROOT / "DMP Installation Worksheet_template_blank.xlsx"
pytestmark = pytest.mark.skipif(not TEMPLATE.exists(), reason="Worksheet template unavailable")


def test_compact_school_export_has_only_its_96_real_master_descriptions(tmp_path):
    design = DMPDesign()
    for number, (start, end) in enumerate(
        [(501, 516), (517, 524), (525, 540), (541, 548),
         (549, 564), (565, 580), (581, 596)], 1
    ):
        zones = list(range(start, end + 1))
        design.rsps.append(RSP(number, f"ROOM {number}", zones))
        design.zones.extend(
            ZoneInfo(zone, f"ROOM POINT {zone}", "Supervisory" if zone >= end - 1 else "Motion")
            for zone in zones
        )
    output = tmp_path / "school-master.xlsx"
    write_dmp_xlsx(design, TEMPLATE, output)
    reread = parse_dmp_worksheet(output)
    descriptions = {zone.number: zone.description for zone in reread.master_zones}
    assert set(descriptions) == set(range(501, 597)), "Template supervisory placeholders became phantom project zones"
    assert descriptions[595] == "PS-7: A/C LOSS"
    assert descriptions[596] == "PS-7: BATT. TRBL"


@pytest.mark.parametrize("editable,expected", [
    ([], {500: "SPARE", 599: "DRAWING ROOM", 601: "OTHER DRAWING ROOM"}),
    ([ZoneInfo(599, "EDITED ROOM", "Motion")],
     {500: "SPARE", 599: "EDITED ROOM", 601: "OTHER DRAWING ROOM"}),
    ([ZoneInfo(599, None, "Motion")], {500: "SPARE", 601: "OTHER DRAWING ROOM"}),
])
def test_master_only_descriptions_survive_with_editable_values_taking_priority(tmp_path, editable, expected):
    design = DMPDesign(
        master_zones=[Zone(500, "SPARE", is_spare=True), Zone(599, "DRAWING ROOM"),
                      Zone(601, "OTHER DRAWING ROOM")],
        zones=editable,
    )
    output = tmp_path / "master-source-priority.xlsx"
    write_dmp_xlsx(design, TEMPLATE, output)
    reread = parse_dmp_worksheet(output)
    assert {zone.number: zone.description for zone in reread.master_zones} == expected


def test_shifted_master_ps_labels_and_blank_rows_survive_round_trip(tmp_path):
    """Master truth: a PS-N pair can label the previous expander's last two points,
    and an expander's range can be blank. Exporting must write those descriptions
    back verbatim — no positional renumbering, SPARE fill, or bare PS-0."""
    design = DMPDesign()
    ranges = [(601, 616), (617, 632), (633, 648), (649, 664)]
    for i, (start, end) in enumerate(ranges):
        design.rsps.append(RSP(5 + i, f"BUILDING {i + 1}", list(range(start, end + 1))))
        for zone in range(start, end + 1):
            if i == 3:
                desc, dtype = "", ("Supervisory" if zone >= end - 1 else "Motion")
            elif zone == end - 1:
                desc, dtype = f"PS-{6 + i}: A/C LOSS", "Supervisory"
            elif zone == end:
                desc, dtype = f"PS-{6 + i}: BATT. TRBL", "Supervisory"
            else:
                desc, dtype = f"ROOM {zone}", "Motion"
            design.zones.append(ZoneInfo(zone, desc, dtype))
    output = tmp_path / "shifted-ps.xlsx"
    write_dmp_xlsx(design, TEMPLATE, output)
    reread = parse_dmp_worksheet(output)
    descriptions = {zone.number: zone.description for zone in reread.master_zones}
    assert descriptions[615] == "PS-6: A/C LOSS"
    assert descriptions[631] == "PS-7: A/C LOSS"
    assert descriptions[647] == "PS-8: A/C LOSS"
    assert 649 not in descriptions and 663 not in descriptions  # blanks stay blank


def test_supervisory_row_outside_every_rsp_keeps_its_ps_number(tmp_path):
    """Rooms can be moved off an expander while its power supply pair is left behind,
    so the PS rows no longer sit in any RSP range. Writing a bare 'PS-0' there loses
    the pair's number; the label already on the row must survive a round trip."""
    design = DMPDesign()
    design.rsps.append(RSP(1, "BUILDING 1", list(range(501, 517))))
    design.zones.extend(ZoneInfo(zone, f"ROOM {zone}", "Motion") for zone in range(501, 515))
    design.zones.append(ZoneInfo(579, "PS-5: A/C LOSS", "Supervisory"))
    design.zones.append(ZoneInfo(580, "PS-5: BATT. TRBL", "Supervisory"))
    output = tmp_path / "unowned-ps.xlsx"
    write_dmp_xlsx(design, TEMPLATE, output)
    reread = parse_dmp_worksheet(output)
    descriptions = {zone.number: zone.description for zone in reread.master_zones}
    assert descriptions[579] == "PS-5: A/C LOSS"
    assert descriptions[580] == "PS-5: BATT. TRBL"
