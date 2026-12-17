"""Regression tests for topology reconstructed from riser vector linework.

The fixtures are deliberately synthetic.  They model CAD conventions seen in
real school drawings without retaining any customer PDF or extracted page data:

* splitter/keypad symbols can be drawn inside a larger MSP/RSP rectangle;
* a cable can use a curved jump-over at an independent crossing; and
* KP and LX wiring can share a connected drawing component while remaining
  electrically separate.
"""
from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import extract_topology as topology  # noqa: E402
from extract_topology import Device, TextSpan, reconstruct_edges  # noqa: E402
from generate_dmp_ws import (  # noqa: E402
    _apply_phase3_topology,
    _auto_derive_splitter_io,
    _format_duplicate_splitter_notes,
    _phase3_topology_complete,
)
from parse_dmp_worksheet import DMPDesign, Keypad, RSP, Splitter  # noqa: E402


def _device(kind: str, device_id: str, x: float, y: float) -> Device:
    return Device(
        kind=kind,
        id=device_id,
        anchor=TextSpan(device_id, x - 2, y - 2, x + 2, y + 2),
    )


def test_embedded_symbols_keep_compact_connection_footprints(monkeypatch):
    """An enclosing location box must not make its devices indistinguishable."""
    enclosure = (0.0, 0.0, 200.0, 200.0)
    rsp = _device("RSP", "RSP1", 80, 80)
    splitter = _device("SPLITTER", "710-LX500-2", 165, 90)
    keypad = _device("KEYPAD", "KEYPAD 2", 145, 130)
    monkeypatch.setattr(topology, "_riser_rectangles",
                        lambda _path, _page: [enclosure])

    footprints, splitter_on_rsp = topology.compute_device_footprints(
        [rsp, splitter, keypad], [], Path("unused.pdf"), 0)

    assert footprints[rsp.id] == enclosure
    assert footprints[splitter.id] != enclosure
    assert footprints[keypad.id] != enclosure
    assert splitter_on_rsp == {splitter.id: rsp.id}


def test_jump_over_gap_reconnects_cable_without_joining_crossed_line():
    """A missing curve segment in a bridge hop is still one logical cable."""
    kp1 = _device("SPLITTER", "710-KP-1", 0, 0)
    kp2 = _device("SPLITTER", "710-KP-2", 100, 0)
    segments = [
        ((0.0, 0.0), (40.0, 0.0)),
        ((60.0, 0.0), (100.0, 0.0)),
        ((50.0, -40.0), (50.0, 40.0)),
    ]
    footprints = {
        kp1.id: (-5.0, -5.0, 5.0, 5.0),
        kp2.id: (95.0, -5.0, 105.0, 5.0),
    }

    edges = reconstruct_edges(
        segments, [kp1, kp2], [], footprints=footprints)

    assert [(edge.src.id, edge.dst.id) for edge in edges] == [
        (kp1.id, kp2.id),
    ]


def test_reconstruction_respects_bus_family_and_true_upstream_order():
    """Nearest geometry cannot attach a leaf to a downstream/cross-bus device."""
    msp = _device("MSP", "MSP", 0, 0)
    lx1 = _device("SPLITTER", "710-LX500-1", 20, 0)
    kp1 = _device("SPLITTER", "710-KP-1", 30, 0)
    rsp = _device("RSP", "RSP1", 70, 0)
    keypad = _device("KEYPAD", "KEYPAD 2", 90, 0)
    lx2 = _device("SPLITTER", "710-LX500-2", 100, 0)
    devices = [msp, lx1, kp1, rsp, keypad, lx2]
    segments = [
        ((20.0, 0.0), (30.0, 0.0)),
        ((30.0, 0.0), (70.0, 0.0)),
        ((70.0, 0.0), (90.0, 0.0)),
        ((90.0, 0.0), (100.0, 0.0)),
    ]
    footprints = {
        msp.id: (-5.0, -5.0, 25.0, 5.0),
        lx1.id: (15.0, -5.0, 25.0, 5.0),
        kp1.id: (25.0, -5.0, 35.0, 5.0),
        rsp.id: (65.0, -5.0, 75.0, 5.0),
        keypad.id: (85.0, -5.0, 95.0, 5.0),
        lx2.id: (95.0, -5.0, 105.0, 5.0),
    }

    pairs = {
        (edge.src.id, edge.dst.id)
        for edge in reconstruct_edges(segments, devices, [], footprints=footprints)
    }

    assert (lx1.id, rsp.id) in pairs
    assert (kp1.id, keypad.id) in pairs
    assert (lx1.id, lx2.id) in pairs
    assert not any(
        ("KP" in src and (dst.startswith("RSP") or "LX" in dst))
        or ("LX" in src and (dst.startswith("KEYPAD") or "-KP-" in dst))
        for src, dst in pairs
    )


def test_leaf_touched_by_two_components_keeps_only_closest_feed():
    """A large RSP footprint may touch two nets, but its input has one source."""
    distant = _device("SPLITTER", "710-LX500-1", 0, 0)
    local = _device("SPLITTER", "710-LX500-2", 100, 20)
    rsp = _device("RSP", "RSP1", 90, 10)
    footprints = {
        distant.id: (-5.0, -5.0, 5.0, 5.0),
        local.id: (95.0, 15.0, 105.0, 25.0),
        rsp.id: (75.0, -5.0, 105.0, 25.0),
    }
    segments = [
        ((0.0, 0.0), (75.0, 0.0)),
        ((100.0, 10.0), (100.0, 20.0)),
    ]

    edges = reconstruct_edges(
        segments, [distant, local, rsp], [], footprints=footprints)

    assert [(edge.src.id, edge.dst.id) for edge in edges] == [
        (local.id, rsp.id),
    ]


def test_phase3_does_not_invent_panel_feeds_for_unseen_inputs():
    """Missing extracted feeds must trigger fallback, not duplicate MSP roots."""
    design = DMPDesign(
        rsps=[RSP(number=1, location="ROOM")],
        splitters=[
            Splitter("710-LX500-1", "LX", outputs=[]),
            Splitter("710-LX500-2", "LX", outputs=[]),
        ],
    )
    lx1 = _device("SPLITTER", "710-LX500-1", 0, 0)
    rsp = _device("RSP", "RSP1", 100, 0)

    _apply_phase3_topology(
        design,
        [topology.Edge(src=lx1, dst=rsp)],
        [lx1],
    )

    assert design.splitters[0].inputs == {}
    assert design.splitters[1].inputs == {}
    assert _phase3_topology_complete(design) is False


def test_phase3_rejects_cross_bus_edges_defensively():
    design = DMPDesign(
        rsps=[RSP(number=1, location="ROOM")],
        keypads=[Keypad(number=2, source="", location="OFFICE")],
        splitters=[
            Splitter("710-LX500-1", "LX", outputs=[]),
            Splitter("710-KP-1", "KP", outputs=[]),
        ],
    )
    lx = _device("SPLITTER", "710-LX500-1", 0, 0)
    kp = _device("SPLITTER", "710-KP-1", 0, 10)
    rsp = _device("RSP", "RSP1", 100, 0)
    keypad = _device("KEYPAD", "KEYPAD 2", 100, 10)

    applied = _apply_phase3_topology(
        design,
        [
            topology.Edge(src=kp, dst=rsp),
            topology.Edge(src=lx, dst=keypad),
            topology.Edge(src=kp, dst=lx),
        ],
        [lx, kp],
    )

    assert applied == 0
    assert all(splitter.outputs == ["Spare"] * 3
               for splitter in design.splitters)
    assert all(splitter.inputs == {} for splitter in design.splitters)


def test_phase3_maps_preserved_splitter_ids_before_location_order_fallback():
    """Location-sorted worksheet rows must not renumber electrical identities."""
    design = DMPDesign(splitters=[
        # Deliberately opposite the electrical/ID order, as happens when the
        # remote room sorts before the MSP room.
        Splitter("710-LX500-2", "LX", location="A REMOTE", outputs=[]),
        Splitter("710-LX500-1", "LX", location="Z MSP", outputs=[]),
    ])
    msp = _device("MSP", "MSP", 0, 0)
    lx1 = _device("SPLITTER", "710-LX500-1", 10, 0)
    lx2 = _device("SPLITTER", "710-LX500-2", 20, 0)

    _apply_phase3_topology(
        design,
        [
            topology.Edge(src=msp, dst=lx1),
            topology.Edge(src=lx1, dst=lx2),
        ],
        [lx1, lx2],
    )

    by_id = {splitter.id: splitter for splitter in design.splitters}
    assert by_id[lx1.id].inputs == {
        "LX-Bus In": "500 BUS IN FROM XR/550",
    }
    assert by_id[lx1.id].outputs[0] == f"To {lx2.id}"
    assert by_id[lx2.id].inputs == {"LX-Bus In": f"From {lx1.id}"}


def test_auto_derive_uses_electrical_ids_not_location_storage_order():
    """Fallback roots and assignments must follow printed splitter numbers."""
    storage_order = [
        "710-LX500-3",
        "710-LX500-2",
        "710-LX500-1",
        "710-KP-2",
        "710-KP-1",
    ]
    design = DMPDesign(
        rsps=[RSP(number=number, location=f"RSP ROOM {number}")
              for number in range(1, 4)],
        keypads=[Keypad(number=number, source="", location=f"KP ROOM {number}")
                 for number in range(1, 5)],
        splitters=[
            Splitter("710-LX500-3", "LX", location="A CAFETERIA", outputs=[]),
            Splitter("710-LX500-2", "LX", location="B EAST", outputs=[]),
            Splitter("710-LX500-1", "LX", location="C MAIN", outputs=[]),
            Splitter("710-KP-2", "KP", location="A CAFETERIA", outputs=[]),
            Splitter("710-KP-1", "KP", location="C MAIN", outputs=[]),
        ],
    )

    _auto_derive_splitter_io(design)

    assert [splitter.id for splitter in design.splitters] == storage_order
    by_id = {splitter.id: splitter for splitter in design.splitters}
    assert by_id["710-LX500-1"].inputs == {
        "LX-Bus In": "500 BUS IN FROM XR/550",
    }
    assert by_id["710-LX500-1"].outputs == [
        "RSP 1", "To 710-LX500-2", "To 710-LX500-3",
    ]
    assert by_id["710-LX500-2"].inputs == {
        "LX-Bus In": "From 710-LX500-1",
    }
    assert by_id["710-LX500-2"].outputs == ["RSP 2", "Spare", "Spare"]
    assert by_id["710-LX500-3"].inputs == {
        "LX-Bus In": "From 710-LX500-1",
    }
    assert by_id["710-LX500-3"].outputs == ["RSP 3", "Spare", "Spare"]
    assert by_id["710-KP-1"].inputs == {
        "KP-Bus In": "KEYPAD BUS IN FROM XR/550",
    }
    assert by_id["710-KP-1"].outputs == [
        "KEYPAD #2", "KEYPAD #3", "To 710-KP-2",
    ]
    assert by_id["710-KP-2"].inputs == {
        "KP-Bus In": "From 710-KP-1",
    }
    assert by_id["710-KP-2"].outputs == ["KEYPAD #4", "Spare", "Spare"]


def test_phase3_completeness_rejects_two_roots_on_same_panel_port():
    kp_design = DMPDesign(splitters=[
        Splitter("710-KP-1", "KP",
                 inputs={"KP-Bus In": "KEYPAD BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
        Splitter("710-KP-2", "KP",
                 inputs={"KP-Bus In": "KEYPAD BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
    ])
    lx_design = DMPDesign(splitters=[
        Splitter("710-LX500-1", "LX",
                 inputs={"LX-Bus In": "500 BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
        Splitter("710-LX500-2", "LX",
                 inputs={"LX-Bus In": "500 BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
    ])

    assert _phase3_topology_complete(kp_design) is False
    assert _phase3_topology_complete(lx_design) is False


def test_phase3_completeness_allows_one_root_per_distinct_lx_bus():
    design = DMPDesign(splitters=[
        Splitter("710-LX500-1", "LX",
                 inputs={"LX-Bus In": "500 BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
        Splitter("710-LX600-1", "LX",
                 inputs={"LX-Bus In": "600 BUS IN FROM XR/550"},
                 outputs=["Spare"] * 3),
    ])

    assert _phase3_topology_complete(design) is True


def test_disambiguate_duplicate_splitters_assigns_next_free_slot_on_same_bus():
    dup_a = _device("SPLITTER", "710-LX500-3", 100, 100)
    dup_a.location = "BLDG A"
    dup_b = _device("SPLITTER", "710-LX500-3", 300, 100)
    dup_b.location = "BLDG B"
    devices = [
        _device("SPLITTER", "710-LX500-1", 0, 0),
        _device("SPLITTER", "710-LX500-2", 50, 0),
        dup_a,
        _device("SPLITTER", "710-LX500-4", 200, 100),
        dup_b,
        _device("SPLITTER", "710-KP-1", 0, 50),
        _device("SPLITTER", "710-KP-2", 50, 50),
        _device("SPLITTER", "710-KP-2", 150, 50),
    ]

    updated, notes = topology.disambiguate_duplicate_splitters(devices)

    assert [d.id for d in updated] == [
        "710-LX500-1", "710-LX500-2", "710-LX500-3", "710-LX500-4",
        "710-LX500-5", "710-KP-1", "710-KP-2", "710-KP-3",
    ]
    assert dup_b.id == "710-LX500-3"  # input Device not mutated
    assert len(notes) == 2
    assert "710-LX500-5" in notes[0] and "BLDG B" in notes[0]
    assert "710-KP-3" in notes[1]


def test_disambiguate_duplicate_splitters_fills_missing_slot_before_appending():
    devices = [
        _device("SPLITTER", "710-LX500-1", 0, 0),
        _device("SPLITTER", "710-LX500-2", 50, 0),
        _device("SPLITTER", "710-LX500-2", 150, 0),
        _device("SPLITTER", "710-LX500-4", 250, 0),
    ]

    updated, notes = topology.disambiguate_duplicate_splitters(devices)

    assert [d.id for d in updated] == [
        "710-LX500-1", "710-LX500-2", "710-LX500-3", "710-LX500-4",
    ]
    assert len(notes) == 1


def test_splitter_inside_msp_box_maps_to_msp_and_prefers_rsp_if_shared(monkeypatch):
    msp_box = (0.0, 0.0, 200.0, 300.0)
    shared_box = (300.0, 0.0, 500.0, 300.0)
    msp = _device("MSP", "MSP", 100, 150)
    lx600 = _device("SPLITTER", "710-LX600-1", 50, 40)
    rsp1 = _device("RSP", "RSP1", 400, 150)
    shared_msp = _device("MSP", "MSP", 400, 200)
    shared_lx = _device("SPLITTER", "710-LX500-1", 350, 40)
    monkeypatch.setattr(topology, "_riser_rectangles",
                        lambda _path, _page: [msp_box, shared_box])

    _, splitter_on_rsp = topology.compute_device_footprints(
        [msp, lx600], [], Path("unused.pdf"), 0)
    assert splitter_on_rsp == {"710-LX600-1": "MSP"}

    _, shared_map = topology.compute_device_footprints(
        [shared_msp, rsp1, shared_lx], [], Path("unused.pdf"), 0)
    assert shared_map == {"710-LX500-1": "RSP1"}


def test_colocated_keypad_inside_rsp_box_connects_to_cabinet_kp_splitter():
    """A keypad drawn inside an RSP cabinet beside its KP splitter connects even
    without an explicit internal wire, while service KP1 and wired keypads are untouched."""
    msp = _device("MSP", "MSP", 50, 50)
    kp1 = _device("SPLITTER", "710-KP-1", 80, 50)
    service_kp = _device("KEYPAD", "KEYPAD 1", 90, 90)
    rsp3 = _device("RSP", "RSP3", 500, 500)
    kp2 = _device("SPLITTER", "710-KP-2", 480, 440)
    keypad3 = _device("KEYPAD", "KEYPAD 3", 580, 530)
    rsp4 = _device("RSP", "RSP4", 800, 500)
    kp3 = _device("SPLITTER", "710-KP-3", 780, 440)
    keypad4 = _device("KEYPAD", "KEYPAD 4", 880, 530)

    footprints = {
        "MSP": (0.0, 0.0, 140.0, 140.0),
        "710-KP-1": (50.0, 20.0, 110.0, 80.0),
        "KEYPAD 1": (70.0, 70.0, 110.0, 110.0),
        "RSP3": (430.0, 410.0, 620.0, 590.0),
        "710-KP-2": (450.0, 415.0, 520.0, 470.0),
        "KEYPAD 3": (550.0, 505.0, 610.0, 560.0),  # does not touch 710-KP-2
        "RSP4": (730.0, 410.0, 920.0, 590.0),
        "710-KP-3": (750.0, 415.0, 820.0, 470.0),
        "KEYPAD 4": (850.0, 505.0, 910.0, 560.0),
    }
    # Wire feeds 710-KP-1 -> 710-KP-2 and 710-KP-1 -> 710-KP-3, plus an
    # explicit wire from 710-KP-1 directly to KEYPAD 4 (must NOT be overridden).
    segments = [
        ((80.0, 50.0), (480.0, 50.0)),
        ((480.0, 50.0), (480.0, 440.0)),
        ((480.0, 50.0), (780.0, 50.0)),
        ((780.0, 50.0), (780.0, 440.0)),
        ((80.0, 50.0), (80.0, 650.0)),
        ((80.0, 650.0), (880.0, 650.0)),
        ((880.0, 650.0), (880.0, 530.0)),
    ]

    pairs = {
        (edge.src.id, edge.dst.id)
        for edge in reconstruct_edges(
            segments,
            [msp, kp1, service_kp, rsp3, kp2, keypad3, rsp4, kp3, keypad4],
            [],
            footprints=footprints,
        )
    }

    assert ("710-KP-2", "KEYPAD 3") in pairs
    assert ("710-KP-1", "KEYPAD 4") in pairs
    assert ("710-KP-3", "KEYPAD 4") not in pairs
    assert not any(dst == "KEYPAD 1" for _src, dst in pairs)


def test_auto_derive_groups_multi_bus_lx_and_chains_deep_buses():
    """Multi-bus fallback must give each LX bus its own XR/550 root, route RSPs
    by zone bus, and chain 4+ splitters per bus without orphaning any unit."""
    design = DMPDesign(
        rsps=[
            RSP(number=1, location="R1", zones=list(range(501, 517))),
            RSP(number=2, location="R2", zones=list(range(517, 533))),
            RSP(number=3, location="R3", zones=list(range(533, 549))),
            RSP(number=4, location="R4", zones=list(range(549, 565))),
            RSP(number=5, location="R5", zones=list(range(601, 617))),
            RSP(number=6, location="R6", zones=list(range(617, 633))),
            RSP(number=7, location="R7", zones=list(range(633, 649))),
            RSP(number=8, location="R8", zones=list(range(649, 665))),
        ],
        keypads=[
            Keypad(number=1, source="MSP", location="MSP"),
            Keypad(number=2, source="710-KP-1", location="OFFICE"),
            Keypad(number=3, source="710-KP-1", location="MPR"),
            Keypad(number=4, source="710-KP-1", location="WEST"),
        ],
        splitters=[
            *(Splitter(f"710-LX500-{i}", "LX", location=f"L5-{i}", outputs=[]) for i in range(1, 6)),
            *(Splitter(f"710-LX600-{i}", "LX", location=f"L6-{i}", outputs=[]) for i in range(1, 6)),
            *(Splitter(f"710-KP-{i}", "KP", location=f"K-{i}", outputs=[]) for i in range(1, 4)),
        ],
    )

    _auto_derive_splitter_io(design)

    by_id = {s.id: s for s in design.splitters}
    assert by_id["710-LX500-1"].inputs == {"LX-Bus In": "500 BUS IN FROM XR/550"}
    assert by_id["710-LX600-1"].inputs == {"LX-Bus In": "600 BUS IN FROM XR/550"}
    assert by_id["710-KP-1"].inputs == {"KP-Bus In": "KEYPAD BUS IN FROM XR/550"}

    # No LX600 splitter may feed from an LX500 splitter.
    for i in range(2, 6):
        assert "LX600" in by_id[f"710-LX600-{i}"].inputs["LX-Bus In"]
        assert "LX500" in by_id[f"710-LX500-{i}"].inputs["LX-Bus In"]

    # Every splitter, RSP, and non-service keypad forms a complete, valid tree.
    assert _phase3_topology_complete(design) is True

    # Non-service keypad sources match their assigned KP splitter outputs.
    kp_by_num = {k.number: k for k in design.keypads}
    assert kp_by_num[1].source == "MSP"
    for num in (2, 3, 4):
        src = kp_by_num[num].source
        assert f"KEYPAD #{num}" in by_id[src].outputs


def test_format_duplicate_splitter_notes_names_cabinet_or_room():
    raw_devices = [
        _device("SPLITTER", "710-LX500-3", 0, 0),
        _device("SPLITTER", "710-LX500-3", 100, 0),
        _device("SPLITTER", "710-KP-1", 0, 50),
        _device("SPLITTER", "710-KP-1", 100, 50),
        _device("SPLITTER", "710-KP-1", 200, 50),
    ]
    raw_devices[4].location = "ROOM 101"
    devices, _ = topology.disambiguate_duplicate_splitters(raw_devices)
    splitters = [
        Splitter(id=d.id, splitter_type="KP" if "KP" in d.id else "LX",
                 location=d.location or "TBD")
        for d in devices
    ]
    splitter_on_rsp = {
        "710-LX500-4": "RSP4",
        "710-KP-2": "MSP",
    }

    notes = _format_duplicate_splitter_notes(
        raw_devices, devices, splitter_on_rsp, splitters,
    )

    assert notes == [
        "Drawing labels two splitters 710-LX500-3; the one in RSP 4 was renamed 710-LX500-4 — confirm with the designer.",
        "Drawing labels 3 splitters 710-KP-1; the one in MSP was renamed 710-KP-2 — confirm with the designer.",
        "Drawing labels 3 splitters 710-KP-1; the one at ROOM 101 was renamed 710-KP-3 — confirm with the designer.",
    ]
