"""Project session persistence for the field-edit workflow.

A session is the app's working document: a DMPDesign plus editing state,
saved as a human-readable JSON file (.dmps) so a school can be reopened and
finished across multiple site visits. The xlsx outputs are pure artifacts
generated from a session; they are never re-imported (the session is the
source of truth).

Save model: explicit saves only. A background recovery file (<name>.recovery)
is written while the editor has unsaved changes and removed on a clean save,
so a crash never loses field data but nothing is committed without the user
asking.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

from paths import output_dir
from parse_dmp_worksheet import (
    DMPDesign,
    Keypad,
    PowerSupply,
    RSP,
    SiteInfo,
    Splitter,
    Zone,
    ZoneInfo,
    _master_zones_from_point_info,
)
from rl_injector.rl_config import (
    RemoteLinkConfig,
    config_from_dict,
    config_to_dict,
)
from riser_model import (
    DevicePortRef,
    RiserAnnotation,
    RiserDocument,
    RiserElement,
    RiserRoute,
    RiserTitleBlock,
    TopologyConnection,
    default_riser_document,
    derive_legacy_connections,
)
from topology_service import ensure_explicit_topology, project_legacy_topology

# Schema 7 persists detailed symbol style, input side, panel port positions and
# printed location-frame visibility. Older readers must not discard that state.
SCHEMA_VERSION = 8
SESSION_EXT = ".dmps"
RECOVERY_SUFFIX = ".recovery"


class SessionLoadError(Exception):
    """Raised when a session file can't be loaded (corrupt, or newer schema)."""


@dataclass
class Session:
    """A DMPDesign plus the editing state that must survive app restarts."""
    design: DMPDesign
    remotelink: RemoteLinkConfig = field(default_factory=RemoteLinkConfig)
    source_kind: str = ""            # "pdf" | "xlsx" | "manual" | ""
    source_name: str = ""            # original input filename, display only
    topology_confirmed: bool = False
    saved_at: Optional[str] = None   # ISO timestamp of last clean save
    path: Optional[Path] = None      # where this session lives on disk
    # Which worksheet a door chart should be built from, and a fingerprint of
    # the design it was written from. Bookkeeping, not project content, so
    # it's excluded from equality (exports must not "change" a project).
    worksheet_path: Optional[str] = field(default=None, compare=False)
    worksheet_fingerprint: Optional[str] = field(default=None, compare=False)


def renumber_session_keypad(session: Session, number: int, new_number: int) -> Keypad:
    """Move a keypad address and its saved RemoteLink settings together."""
    from hardware import renumber_keypad

    keypad = renumber_keypad(session.design, number, new_number)
    if number != new_number:
        configured = session.remotelink.keypads.pop(number, None)
        session.remotelink.keypads.pop(new_number, None)
        if configured is not None:
            session.remotelink.keypads[new_number] = configured
    return keypad


@dataclass
class SessionSummary:
    """Cheap listing entry for the recent-projects screen."""
    path: Path
    school_name: str
    saved_at: Optional[str]
    source_name: str


def create_blank_session(
    site_info: SiteInfo,
    *,
    title_block_updates: Mapping[str, str] | None = None,
) -> Session:
    """Create a manual project from site metadata without touching disk.

    The returned project uses the existing design, topology, riser, and
    persistence models.  Hardware and wiring remain empty until the editor
    authoring flow adds them.
    """
    design = DMPDesign(site_info=site_info, topology_source="manual")
    document = default_riser_document(design)
    title_fields = {f.name for f in dataclasses.fields(RiserTitleBlock)}
    for field_name, value in (title_block_updates or {}).items():
        if field_name in title_fields:
            setattr(document.title_block, field_name, value)
    design.riser_document = document
    return Session(design=design, source_kind="manual", source_name="")


# -------- dirs / naming --------

def sessions_dir() -> Path:
    """App-managed session folder, under the user-configurable output root."""
    d = output_dir() / "Sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _slugify(name: str) -> str:
    # Same shape as inject_door_chart._slugify (copied to avoid importing the
    # xlsx-injection module just for a filename).
    slug = re.sub(r"[^A-Za-z0-9]+", "_", (name or "").strip()).strip("_")
    return slug or "UNTITLED"


def default_session_path(design: DMPDesign) -> Path:
    stem = _slugify(design.site_info.school_name or '')
    # Generated filenames must be portable, even when created on macOS.
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", stem, re.IGNORECASE):
        stem = "_" + stem
    return sessions_dir() / f"{stem}{SESSION_EXT}"


def unique_session_path(design: DMPDesign) -> Path:
    """A session path for a brand-new project that won't clobber an existing save.

    Importing a worksheet (.xlsx) starts a *new* project, but default_session_path
    keys only on the school name — so a second project for the same school would
    overwrite the first. When the default slot is already taken on disk, fall back
    to ' (2)', ' (3)', … leaving the prior project's .dmps intact. Recovery-only
    slots are reserved too, so initial saving never clears older unsaved work.
    """
    base = default_session_path(design)
    if not base.exists() and not recovery_path(base).exists():
        return base
    n = 2
    while True:
        cand = base.parent / f"{base.stem} ({n}){base.suffix}"
        if not cand.exists() and not recovery_path(cand).exists():
            return cand
        n += 1


def recovery_path(session_path: Path) -> Path:
    return session_path.parent / (session_path.name + RECOVERY_SUFFIX)


def worksheet_fingerprint(design: DMPDesign) -> str:
    """A hash of everything the worksheet is written from.

    The riser drawing is left out: moving riser symbols doesn't change the
    worksheet, so it shouldn't make a door chart look out of date."""
    snapshot = copy.deepcopy(design)
    project_legacy_topology(snapshot)
    sync_master_zones(snapshot)
    data = design_to_dict(snapshot)
    data.pop("riser_document", None)
    data.pop("import_notes", None)
    text = json.dumps(data, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_worksheet(session: Session, worksheet: Path, fingerprint: str,
                     *, update_file: bool) -> None:
    """Remember the worksheet a door chart should use.

    update_file also writes the record into the saved project, so it survives
    closing the app without another save. Only pass it when the editor has no
    unsaved changes: touching the file then would make a pending crash-recovery
    snapshot look older than the project and stop it from being offered."""
    session.worksheet_path = str(worksheet)
    session.worksheet_fingerprint = fingerprint
    if not update_file or session.path is None or not Path(session.path).exists():
        return
    # Bookkeeping only: a failed write leaves the record in memory for the next save.
    with contextlib.suppress(OSError, ValueError):
        target = Path(session.path)
        data = json.loads(target.read_text(encoding="utf-8"))
        data["worksheet"] = {"path": session.worksheet_path, "fingerprint": fingerprint}
        _atomic_write(target, json.dumps(data, indent=1))


# -------- DMPDesign <-> dict --------

def design_to_dict(design: DMPDesign) -> dict:
    from project_locations import sync_project_locations
    sync_project_locations(design)
    # asdict handles every nested dataclass. LocationConflict objects in
    # design.conflicts are also dataclasses; their (value, source) option
    # tuples become JSON lists and are re-tupled on load.
    return dataclasses.asdict(design)


def _site_info_from_dict(d: dict) -> SiteInfo:
    fields = {f.name for f in dataclasses.fields(SiteInfo)}
    return SiteInfo(**{k: v for k, v in d.items() if k in fields})


def _splitter_from_dict(d: dict) -> Splitter:
    return Splitter(
        id=d.get("id", ""),
        splitter_type=d.get("splitter_type", ""),
        location=d.get("location"),
        inputs=dict(d.get("inputs") or {}),
        outputs=list(d.get("outputs") or []),
        output_locations=list(d.get("output_locations") or []),
    )


def _rsp_from_dict(d: dict) -> RSP:
    return RSP(
        number=d.get("number", 0),
        location=d.get("location"),
        zones=list(d.get("zones") or []),
        model=d.get("model", "714-16"),
    )


def _keypad_from_dict(d: dict) -> Keypad:
    return Keypad(
        number=d.get("number", 0),
        source=d.get("source"),
        location=d.get("location"),
        global_keypad=bool(d.get("global_keypad", False)),
    )


def _power_supply_from_dict(d: dict) -> PowerSupply:
    return PowerSupply(
        number=d.get("number", 0),
        location=d.get("location"),
        # JSON forces dict keys to strings; relay numbers are ints.
        relays={int(k): v for k, v in (d.get("relays") or {}).items()},
    )


def _zone_info_from_dict(d: dict) -> ZoneInfo:
    rl_type = d.get("rl_type", "")
    if rl_type not in ("", "NT", "EX", "SV"):
        rl_type = ""
    return ZoneInfo(
        number=d.get("number", 0),
        location=d.get("location"),
        device_type=d.get("device_type"),
        partition=d.get("partition"),
        rl_type=rl_type,
    )


def _zone_from_dict(d: dict) -> Zone:
    return Zone(
        number=d.get("number", 0),
        description=d.get("description", ""),
        rsp_number=d.get("rsp_number"),
        is_spare=bool(d.get("is_spare", False)),
        is_ps_ac=bool(d.get("is_ps_ac", False)),
        is_ps_batt=bool(d.get("is_ps_batt", False)),
    )


def _conflict_from_dict(d: dict) -> Any:
    # Lazy import: generate_dmp_ws pulls in the PDF stack, which session.py
    # must not require just to open a saved project.
    from generate_dmp_ws import LocationConflict
    return LocationConflict(
        kind=d.get("kind", ""),
        number=d.get("number", 0),
        label=d.get("label", ""),
        options=[tuple(o) for o in (d.get("options") or [])],
    )


def _connection_from_dict(d: dict) -> TopologyConnection:
    return TopologyConnection(
        id=d.get("id", ""),
        source=DevicePortRef(**(d.get("source") or {})),
        target=DevicePortRef(**(d.get("target") or {})),
        cable_type=d.get("cable_type", "WP240R"),
        status=d.get("status", "new"),
        quantity=max(1, int(d.get("quantity", 1))),
        custom_label=d.get("custom_label"),
    )


def _riser_document_from_dict(d: dict | None) -> RiserDocument | None:
    if not d:
        return None
    title = RiserTitleBlock(**{
        k: v for k, v in (d.get("title_block") or {}).items()
        if k in {f.name for f in dataclasses.fields(RiserTitleBlock)}
    })
    elements = {
        key: RiserElement(
            **{**value, "label_offset": tuple(value.get("label_offset", (0.0, 0.0)))})
        for key, value in (d.get("elements") or {}).items()
    }
    routes = {
        key: RiserRoute(
            connection_id=value.get("connection_id", key),
            points=[tuple(p) for p in value.get("points", [])],
            label_offset=tuple(value.get("label_offset", (0.0, 0.0))),
            manual=bool(value.get("manual", False)),
            label_hidden=bool(value.get("label_hidden", False)),
            label_manual=bool(value.get("label_manual", False)),
        )
        for key, value in (d.get("routes") or {}).items()
    }
    annotations = [RiserAnnotation(
        **{**value, "points": [tuple(p) for p in value.get("points", [])]})
        for value in d.get("annotations") or []
    ]
    return RiserDocument(
        title_block=title,
        elements=elements,
        routes=routes,
        annotations=annotations,
        z_order=list(d.get("z_order") or []),
        unplaced=list(d.get("unplaced") or []),
        page_width=float(d.get("page_width", 36 * 72)),
        page_height=float(d.get("page_height", 24 * 72)),
        layout_version=int(d.get('layout_version', 1)),
        show_location_frames=bool(d.get('show_location_frames', True)),
        fit_warnings=list(d.get('fit_warnings') or []),
    )


def design_from_dict(d: dict) -> DMPDesign:
    from location_model import EquipmentLocation
    from project_locations import sync_project_locations
    design = DMPDesign(
        site_info=_site_info_from_dict(d.get("site_info") or {}),
        splitters=[_splitter_from_dict(x) for x in d.get("splitters") or []],
        rsps=[_rsp_from_dict(x) for x in d.get("rsps") or []],
        keypads=[_keypad_from_dict(x) for x in d.get("keypads") or []],
        power_supplies=[_power_supply_from_dict(x) for x in d.get("power_supplies") or []],
        zones=[_zone_info_from_dict(x) for x in d.get("zones") or []],
        master_zones=[_zone_from_dict(x) for x in d.get("master_zones") or []],
        conflicts=[_conflict_from_dict(x) for x in d.get("conflicts") or []],
        import_notes=[str(x) for x in d.get("import_notes") or [] if str(x).strip()],
        topology_source=d.get("topology_source", ""),
        master_zones_source=d.get("master_zones_source", ""),
        master_rsp_ranges=bool(d.get("master_rsp_ranges", False)),
        dmp_status=d.get("dmp_status", ""),
        connections=[_connection_from_dict(x) for x in d.get("connections") or []],
        riser_document=_riser_document_from_dict(d.get("riser_document")),
        equipment_locations={key: EquipmentLocation(**value)
                             for key, value in (d.get('equipment_locations') or {}).items()},
        device_location_ids=dict(d.get('device_location_ids') or {}),
        location_sync_values=dict(d.get('location_sync_values') or {}),
    )
    sync_project_locations(design)
    return design


# -------- zone sync (the dual-representation contract) --------
#
# design.zones (ZoneInfo, editable in the ZONES tab) is the single source of
# truth for zone data. design.master_zones (Zone) is derived from it and is
# what the door chart consumes. Editors mutate zones, then call
# sync_master_zones before any save or export.

def ensure_editable_zones(design: DMPDesign, *, merge_missing: bool = False) -> None:
    """Synthesize editable ZoneInfo rows for zones the parser could not read.

    Two cases:
      * A worksheet was loaded whose Point Info formulas were never evaluated
        by Excel (openpyxl data_only=True reads None), so the parser got
        master_zones but no zones. Synthesize the editable rows from Master.
      * A Master sheet leaves an installed expander's point range blank (room
        descriptions moved elsewhere or not filled in yet) while the expander
        itself is still defined with its points. Every installed point must
        stay visible and editable, so missing RSP points are added with a blank
        description — Master is the source of truth and never gets SPARE or
        PS-N text invented for cells it left empty. Legacy point-info designs
        still get the positional labels from normalize_zone_descriptions.

    Hardware mutations can request merge_missing to retain Master-only rows
    from partial imports while keeping already edited ZoneInfo objects intact.
    """
    existing = {zone.number for zone in design.zones}
    if design.master_zones and (merge_missing or not design.zones):
        for mz in design.master_zones:
            if mz.number in existing:
                continue
            if mz.is_spare:
                loc, dtype = "SPARE", "Spare"
            elif mz.is_ps_ac or mz.is_ps_batt:
                loc, dtype = mz.description, "Supervisory"
            else:
                loc, dtype = mz.description, "Motion"
            design.zones.append(ZoneInfo(number=mz.number, location=loc,
                                         device_type=dtype, partition=1))
            existing.add(mz.number)
    # A partially evaluated worksheet can leave Master as the only source for some
    # points, so prefer its text before falling back to a positional default.
    master_by_number = {mz.number: mz for mz in design.master_zones}
    added = False
    for rsp in design.rsps:
        ordered = sorted(rsp.zones)
        for index, number in enumerate(ordered):
            if number in existing:
                continue
            mz = master_by_number.get(number)
            if mz is not None:
                if mz.is_spare:
                    loc, dtype = "SPARE", "Spare"
                else:
                    loc = mz.description
                    dtype = "Supervisory" if (mz.is_ps_ac or mz.is_ps_batt) else "Motion"
            else:
                # Master truth: a point the Master sheet leaves blank stays blank in
                # the editor (shown as FILL IN) instead of inventing SPARE / PS text.
                loc = ""
                dtype = ("Supervisory" if len(ordered) >= 2
                         and index >= len(ordered) - 2 else "Motion")
            design.zones.append(ZoneInfo(number=number, location=loc,
                                         device_type=dtype, partition=1))
            existing.add(number)
            added = True
    if added:
        design.zones.sort(key=lambda zone: zone.number)


def normalize_zone_descriptions(design: DMPDesign) -> None:
    """Clean up editable zone rows at load/import time.

    Two static conventions the Zones tab should always reflect:

    1. The last two physical zones of every RSP are the paired power supply's
       supervisory points (second-to-last = A/C LOSS, last = BATT. TRBL). This
       is positional, not content-based, so it overrides any equipment-location
       text that an older Point Info sheet left on those zones. Mirrors the
       positional logic in generate_dmp_ws.py.
    2. A zone with no real description (blank, whitespace-only, or the leftover
       'NEW' placeholder) is an unused point, so it becomes SPARE.

    Step 1 runs first so the supervisory zones carry non-blank labels and are
    left untouched by step 2.

    Designs whose descriptions came from a worksheet Master sheet are left
    alone: Master is the source of truth, so its labels (including a PS-N
    pair that sits in another expander's block) and its blank cells stay
    exactly as written.
    """
    from validation import _PLACEHOLDER_RE

    if design.master_zones_source == "master":
        return

    by_number = {z.number: z for z in design.zones}

    # Step 1 — positional supervisory labels for the last two zones of each RSP.
    for rsp in design.rsps:
        ordered = sorted(rsp.zones)
        if len(ordered) < 2:
            continue
        ac_zi = by_number.get(ordered[-2])
        if ac_zi is not None:
            ac_zi.location = f"PS-{rsp.number}: A/C LOSS"
            ac_zi.device_type = "Supervisory"
        batt_zi = by_number.get(ordered[-1])
        if batt_zi is not None:
            batt_zi.location = f"PS-{rsp.number}: BATT. TRBL"
            batt_zi.device_type = "Supervisory"

    # Step 2 — blank / placeholder descriptions become SPARE.
    for zi in design.zones:
        loc = (zi.location or "").strip()
        if not loc or _PLACEHOLDER_RE.match(loc):
            zi.location = "SPARE"
            zi.device_type = "Spare"


def normalize_rsp_tokens(design: DMPDesign) -> None:
    """Canonicalize splitter output tokens to the written 'RSP-N' convention.

    The PDF topology builders emit legacy 'RSP N' tokens; normalizing once at
    editor entry keeps the naming.rsp_hyphen rule quiet on generator output so
    it only flags hand-typed regressions.
    """
    from validation import rsp_hyphen_fix
    for sp in design.splitters:
        sp.outputs = [rsp_hyphen_fix(o) if o else o for o in sp.outputs]


def sync_master_zones(design: DMPDesign) -> None:
    """Rebuild master_zones from the (possibly edited) zones list.

    _master_zones_from_point_info emits the exact 'SPARE' / 'PS-N: A/C LOSS' /
    'PS-N: BATT. TRBL' phrases the door chart's conditional formatting keys on.
    """
    if design.zones:
        design.master_zones = _master_zones_from_point_info(design.zones, design.rsps)
        # Keep the provenance of a Master-sheet import so a later session load
        # doesn't run the legacy positional normalization over its descriptions.
        if design.master_zones_source != "master":
            design.master_zones_source = "point_info"


# -------- save / load --------

def _session_to_dict(session: Session) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "app_version": _app_version(),
        "saved_at": session.saved_at,
        "source": {"kind": session.source_kind, "name": session.source_name},
        "topology_confirmed": session.topology_confirmed,
        "remotelink": config_to_dict(session.remotelink),
        "worksheet": {"path": session.worksheet_path,
                      "fingerprint": session.worksheet_fingerprint},
        "design": design_to_dict(session.design),
    }


def _session_from_dict(d: dict, path: Path) -> Session:
    version = d.get("schema_version", 0)
    if version > SCHEMA_VERSION:
        raise SessionLoadError(
            f"{path.name} was saved by a newer version of this app "
            f"(schema {version}; this app supports up to {SCHEMA_VERSION}). "
            "Update the app to open it."
        )
    source = d.get("source") or {}
    worksheet = d.get("worksheet") or {}
    design_data = d.get("design") or {}
    design = design_from_dict(design_data)
    if version < 2 or "connections" not in design_data:
        design.connections = derive_legacy_connections(design)
    if design.riser_document is None:
        design.riser_document = default_riser_document(design)
    return Session(
        design=design,
        remotelink=config_from_dict(d.get("remotelink") or {}),
        source_kind=source.get("kind", ""),
        source_name=source.get("name", ""),
        topology_confirmed=bool(d.get("topology_confirmed", False)),
        saved_at=d.get("saved_at"),
        path=path,
        worksheet_path=worksheet.get("path"),
        worksheet_fingerprint=worksheet.get("fingerprint"),
    )


def _app_version() -> str:
    try:
        from paths import resource_path
        return resource_path("VERSION").read_text().strip()
    except Exception:
        return ""


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_session(session: Session, path: Path | None = None) -> Path:
    """Write first, then commit the path/timestamp and clear target recovery."""
    target = path or session.path or default_session_path(session.design)
    ensure_explicit_topology(session.design)
    project_legacy_topology(session.design)
    sync_master_zones(session.design)
    saved_at = datetime.now().isoformat(timespec="seconds")
    payload = _session_to_dict(session)
    payload["saved_at"] = saved_at
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, json.dumps(payload, indent=1))
    session.path = target
    session.saved_at = saved_at
    clear_recovery(target)
    return target


def load_session(path: Path) -> Session:
    path = Path(path)
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionLoadError(f"Couldn't read {path.name}: {exc}") from exc
    return _session_from_dict(d, path)


def list_recent_sessions(limit: int = 10) -> list[SessionSummary]:
    """Most-recently-modified sessions for the home screen."""
    out: list[SessionSummary] = []
    try:
        paths = sorted(sessions_dir().glob(f"*{SESSION_EXT}"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return out
    for p in paths[:limit]:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            school = ((d.get("design") or {}).get("site_info") or {}).get("school_name") or p.stem
            out.append(SessionSummary(
                path=p,
                school_name=school,
                saved_at=d.get("saved_at"),
                source_name=(d.get("source") or {}).get("name", ""),
            ))
        except Exception:
            continue  # unreadable file: skip rather than break the home screen
    return out


# -------- crash recovery --------

def write_recovery(session: Session) -> Path:
    """Background snapshot of unsaved work. Never shown unless offered on open."""
    target = session.path or default_session_path(session.design)
    rec = recovery_path(target)
    ensure_explicit_topology(session.design)
    project_legacy_topology(session.design)
    sync_master_zones(session.design)
    d = _session_to_dict(session)
    d["saved_at"] = datetime.now().isoformat(timespec="seconds")
    rec.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(rec, json.dumps(d, indent=1))
    return rec


def clear_recovery(session_path: Path) -> None:
    try:
        recovery_path(session_path).unlink(missing_ok=True)
    except OSError:
        pass


def pending_recovery(session_path: Path) -> Optional[datetime]:
    """If unsaved work from a crash exists and is newer than the session,
    return its timestamp so the app can offer to recover it."""
    rec = recovery_path(session_path)
    if not rec.exists():
        return None
    try:
        rec_m = rec.stat().st_mtime
        if session_path.exists() and rec_m <= session_path.stat().st_mtime:
            return None
        return datetime.fromtimestamp(rec_m)
    except OSError:
        return None


def load_recovery(session_path: Path) -> Session:
    rec = recovery_path(session_path)
    try:
        d = json.loads(rec.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionLoadError(f"Couldn't read {rec.name}: {exc}") from exc
    try:
        return _session_from_dict(d, session_path)
    except SessionLoadError:
        raise
    except Exception as exc:
        raise SessionLoadError(f"{rec.name} is damaged: {exc}") from exc


def set_aside_recovery(session_path: Path) -> Path | None:
    """Rename an unreadable recovery file so it stops being offered on open,
    without destroying it. Returns the new path, or None if nothing moved."""
    rec = recovery_path(session_path)
    target = rec.with_name(rec.name + ".unreadable")
    try:
        os.replace(rec, target)
    except OSError:
        return None
    return target
