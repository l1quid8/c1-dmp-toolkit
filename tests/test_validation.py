"""Tests for validation.py — the finalize-gate rule engine.

One positive and one negative case per rule, plus badge aggregation. These
rules are the contract for what 'FINAL' means; a FINAL worksheet must never
ship with a blank zone, a placeholder, or unreviewed auto-derived wiring.

Run: pytest tests/test_validation.py
"""
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from parse_dmp_worksheet import (  # noqa: E402
    DMPDesign,
    RSP,
    SiteInfo,
    Splitter,
    ZoneInfo,
)
from riser_model import DevicePortRef, TopologyConnection  # noqa: E402
from validation import (  # noqa: E402
    Issue,
    badge_counts,
    errors,
    finalize_ok,
    rsp_hyphen_fix,
    validate_design,
)
from rl_injector.rl_config import RLComm, RemoteLinkConfig  # noqa: E402


def _valid_design() -> DMPDesign:
    """A design that passes every rule (the baseline each test perturbs)."""
    return DMPDesign(
        site_info=SiteInfo(
            school_name="MAPLEWOOD ELEMENTARY SCHOOL",
            ip_address="192.0.2.50",
            default_gateway="192.0.2.1",
            install_date="2026-05-29",
            install_tech="CONVERGEONE",
        ),
        splitters=[Splitter(id="710-LX500-1", splitter_type="LX",
                            outputs=["RSP-1", "710-LX500-2", "SPARE"])],
        rsps=[RSP(number=1, location="FACP ROOM", zones=[501, 502])],
        zones=[
            ZoneInfo(number=501, location="FACP ROOM", device_type="Motion", partition=1),
            ZoneInfo(number=502, location="SPARE", device_type="Spare", partition=1),
        ],
        topology_source="riser",
    )


def _codes(issues: list[Issue]) -> set[str]:
    return {i.code for i in issues}


def test_clean_design_passes():
    issues = validate_design(_valid_design(), topology_confirmed=True)
    assert errors(issues) == []
    assert finalize_ok(issues)


# -------- site.required_missing --------

def test_missing_site_fields_error():
    design = _valid_design()
    design.site_info.ip_address = None
    design.site_info.default_gateway = "  "
    issues = validate_design(design, topology_confirmed=True)
    missing = [i for i in issues if i.code == "site.required_missing"]
    assert {i.ref for i in missing} == {"field:ip_address", "field:default_gateway"}
    assert all(i.tab == "SITE" and i.severity == "error" for i in missing)
    assert not finalize_ok(issues)


# -------- zone description rules --------

def test_blank_zone_desc_errors():
    design = _valid_design()
    design.zones[0].location = ""
    issues = validate_design(design, topology_confirmed=True)
    assert "zone.blank_desc" in _codes(issues)
    blank = next(i for i in issues if i.code == "zone.blank_desc")
    assert blank.ref == "zone:501" and blank.tab == "ZONES"


def test_new_placeholder_errors():
    design = _valid_design()
    design.zones[0].location = "NEW"
    issues = validate_design(design, topology_confirmed=True)
    assert "zone.new_placeholder" in _codes(issues)


def test_spare_case_errors():
    design = _valid_design()
    design.zones[1].location = "Spare"
    issues = validate_design(design, topology_confirmed=True)
    assert "zone.spare_case" in _codes(issues)


def test_uppercase_spare_passes():
    issues = validate_design(_valid_design(), topology_confirmed=True)
    assert "zone.spare_case" not in _codes(issues)
    assert "zone.blank_desc" not in _codes(issues)


# -------- naming.rsp_hyphen --------

def test_unhyphenated_rsp_in_splitter_output_errors():
    design = _valid_design()
    design.splitters[0].outputs[0] = "RSP 1"
    issues = validate_design(design, topology_confirmed=True)
    hits = [i for i in issues if i.code == "naming.rsp_hyphen"]
    assert hits and hits[0].tab == "SPLITTERS"
    assert hits[0].ref == "splitter:710-LX500-1"


def test_unhyphenated_rsp_in_zone_desc_errors():
    design = _valid_design()
    design.zones[0].location = "NEXT TO RSP3"
    issues = validate_design(design, topology_confirmed=True)
    hits = [i for i in issues if i.code == "naming.rsp_hyphen"]
    assert hits and hits[0].ref == "zone:501"


def test_hyphenated_rsp_passes():
    issues = validate_design(_valid_design(), topology_confirmed=True)
    assert "naming.rsp_hyphen" not in _codes(issues)


def test_rsp_hyphen_fix():
    assert rsp_hyphen_fix("RSP 3") == "RSP-3"
    assert rsp_hyphen_fix("RSP3") == "RSP-3"
    assert rsp_hyphen_fix("RSP-3") == "RSP-3"
    assert rsp_hyphen_fix("To RSP 12 and RSP4") == "To RSP-12 and RSP-4"


# -------- conflicts.unresolved --------

def test_unresolved_conflict_errors():
    from generate_dmp_ws import LocationConflict
    design = _valid_design()
    design.conflicts.append(LocationConflict(
        kind="RSP", number=1, label="RSP 1 location",
        options=[("A", "src1"), ("B", "src2")],
    ))
    issues = validate_design(design, topology_confirmed=True)
    assert "conflicts.unresolved" in _codes(issues)
    assert not finalize_ok(issues)


# -------- import.note --------

def test_import_note_is_warning_on_splitters_and_clears_when_dismissed():
    design = _valid_design()
    note = ("Drawing labels two splitters 710-LX500-3; the one in RSP 4 "
            "was renamed 710-LX500-5 — confirm with the designer.")
    design.import_notes.append(note)

    issues = validate_design(design, topology_confirmed=True)
    matches = [i for i in issues if i.code == "import.note"]
    assert len(matches) == 1
    assert matches[0].severity == "warning"
    assert matches[0].tab == "SPLITTERS"
    assert matches[0].message == note
    assert finalize_ok(issues)  # warnings do not block finalizing

    design.import_notes.clear()
    assert "import.note" not in _codes(validate_design(design, topology_confirmed=True))


# -------- topology.unconfirmed --------

@pytest.mark.parametrize("source,severity,phrase", [
    ("riser", "warning", "source riser"),
    ("auto-derived", "error", "checked against the riser"),
    ("manual", "warning", "when complete"),
    ("", "warning", "marked as reviewed"),
])
def test_topology_review_guidance_matches_provenance(source, severity, phrase):
    design = _valid_design()
    design.topology_source = source
    issue = next(i for i in validate_design(design, topology_confirmed=False)
                 if i.code == "topology.unconfirmed")
    assert issue.severity == severity
    assert phrase in issue.message
    if source == "manual":
        assert "riser" not in issue.message.lower()
        assert "extraction" not in issue.message.lower()


def test_auto_derived_unconfirmed_is_error():
    design = _valid_design()
    design.topology_source = "auto-derived"
    issues = validate_design(design, topology_confirmed=False)
    topo = next(i for i in issues if i.code == "topology.unconfirmed")
    assert topo.severity == "error"
    assert not finalize_ok(issues)


def test_riser_unconfirmed_is_warning():
    issues = validate_design(_valid_design(), topology_confirmed=False)
    topo = next(i for i in issues if i.code == "topology.unconfirmed")
    assert topo.severity == "warning"
    assert finalize_ok(issues)  # warnings don't block


def test_confirmed_topology_silent():
    issues = validate_design(_valid_design(), topology_confirmed=True)
    assert "topology.unconfirmed" not in _codes(issues)


# -------- capacity.exceeded --------

def test_over_capacity_errors():
    from hardware import MAX_EXPANDERS, MAX_KEYPADS, MAX_LX_SPLITTERS
    from parse_dmp_worksheet import Keypad
    design = _valid_design()
    design.rsps = [RSP(number=n, location="X", zones=[501 + 16 * (n - 1)])
                   for n in range(1, MAX_EXPANDERS + 2)]
    design.splitters = [Splitter(id=f"710-LX500-{n}", splitter_type="LX",
                                 outputs=["Spare"] * 3)
                        for n in range(1, MAX_LX_SPLITTERS + 2)]
    design.keypads = [Keypad(number=n, source="MSP")
                      for n in range(1, MAX_KEYPADS + 2)]
    issues = validate_design(design, topology_confirmed=True)
    caps = [i for i in issues if i.code == "capacity.exceeded"]
    assert {i.tab for i in caps} == {"RSP/POWER", "SPLITTERS", "KEYPADS"}
    assert not finalize_ok(issues)


def test_within_capacity_silent():
    issues = validate_design(_valid_design(), topology_confirmed=True)
    assert "capacity.exceeded" not in _codes(issues)


# -------- keypad.source_missing --------

def test_sourceless_keypad_errors():
    from parse_dmp_worksheet import Keypad
    design = _valid_design()
    design.keypads = [Keypad(number=1, source="MSP"),
                      Keypad(number=2, source=None)]
    issues = validate_design(design, topology_confirmed=True)
    hits = [i for i in issues if i.code == "keypad.source_missing"]
    assert len(hits) == 1 and hits[0].ref == "keypad:2"
    assert hits[0].tab == "KEYPADS"


def test_sourced_keypads_silent():
    from parse_dmp_worksheet import Keypad
    design = _valid_design()
    design.keypads = [Keypad(number=1, source="MSP")]
    issues = validate_design(design, topology_confirmed=True)
    assert "keypad.source_missing" not in _codes(issues)


# -------- RemoteLink configuration warnings --------

def test_remotelink_config_issue_routes_to_warning_badge_without_blocking():
    """Configuration problems are review warnings, not worksheet hard stops."""
    design = _valid_design()
    design.site_info.school_code = "2250"
    config = RemoteLinkConfig(comm=RLComm(port="70000"))

    issues = validate_design(
        design, topology_confirmed=True, remotelink=config,
    )
    hit = next(i for i in issues if i.code == "remotelink.port_invalid")

    assert hit.tab == "REMOTELINK"
    assert hit.severity == "warning"
    assert finalize_ok(issues)

# -------- topology.duplicate_port (generation only) --------

def test_duplicate_topology_ports_are_reported_only_for_generation():
    design = _valid_design()
    design.connections = [
        TopologyConnection(
            "edge-1",
            DevicePortRef("MSP", "LX500"),
            DevicePortRef("710-LX500-1", "IN"),
        ),
        TopologyConnection(
            "edge-2",
            DevicePortRef("MSP", "LX500"),
            DevicePortRef("RSP-1", "IN"),
        ),
        TopologyConnection(
            "edge-3",
            DevicePortRef("710-LX500-1", "OUT1"),
            DevicePortRef("RSP-1", "IN"),
        ),
    ]

    live_issues = validate_design(design, topology_confirmed=True)
    generation_issues = validate_design(
        design, topology_confirmed=True, for_generation=True)

    assert "topology.duplicate_port" not in _codes(live_issues)
    duplicates = [
        issue for issue in generation_issues
        if issue.code == "topology.duplicate_port"
    ]
    assert [issue.message for issue in duplicates] == [
        "MSP LX500 has 2 outgoing connections",
        "RSP-1 IN has 2 incoming connections",
    ]
    assert all(issue.severity == "error" and issue.tab == "SPLITTERS"
               for issue in duplicates)


# -------- aggregation --------

def test_badge_counts_group_errors_by_tab():
    design = _valid_design()
    design.site_info.ip_address = None          # 1 SITE error
    design.zones[0].location = "NEW"            # 1 ZONES error
    design.zones[1].location = ""               # 1 ZONES error
    issues = validate_design(design, topology_confirmed=False)  # riser warning: no badge
    counts = badge_counts(issues)
    assert counts == {"SITE": 1, "ZONES": 2}
