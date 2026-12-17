"""Design validation for the field-edit workflow.

One rule set drives two consumers: the finalize gate (a FINAL worksheet may
only be generated when there are zero error-severity issues) and the live
tab badges in the editor. Rules are pure functions over a DMPDesign so they
are unit-testable without Tk.
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from dataclasses import dataclass, replace
from typing import Callable, Iterator, Optional

from parse_dmp_worksheet import DMPDesign
from rl_injector.rl_config import RemoteLinkConfig, resolve_config, validate_config

# Tabs the editor exposes; Issue.tab routes badges and "Go to" buttons.
TAB_SITE = "SITE"
TAB_ZONES = "ZONES"
TAB_SPLITTERS = "SPLITTERS"
TAB_KEYPADS = "KEYPADS"
TAB_POWER = "RSP/POWER"
TAB_REMOTELINK = "REMOTELINK"


@dataclass(frozen=True)
class Issue:
    code: str                 # e.g. "zone.blank_desc"
    severity: str             # "error" | "warning"
    tab: str                  # TAB_* constant
    ref: Optional[str]        # "zone:507", "splitter:710-LX500-1", "field:ip_address"
    message: str


# Zone descriptions that are placeholders, not real rooms. "NEW" is what the
# generator historically emitted for unresolved locations.
_PLACEHOLDER_RE = re.compile(r"^\s*NEW\s*$", re.I)

# 'RSP 3' / 'RSP3' where the convention is 'RSP-3'.
_RSP_UNHYPHENATED_RE = re.compile(r"\bRSP\s*(\d+)\b")


def rsp_hyphen_fix(text: str) -> str:
    """Normalize 'RSP 3'/'RSP3' to 'RSP-3' (the auto-fix the UI offers)."""
    return _RSP_UNHYPHENATED_RE.sub(r"RSP-\1", text)


# -------- rules --------

def _rule_site_required(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    required = [
        ("ip_address", "Panel IP address"),
        ("default_gateway", "Default gateway"),
        ("install_date", "Install date"),
        ("install_tech", "Install tech"),
    ]
    for field_name, label in required:
        value = getattr(design.site_info, field_name, None)
        if not (value or "").strip():
            yield Issue(
                code="site.required_missing", severity="error", tab=TAB_SITE,
                ref=f"field:{field_name}", message=f"{label} is missing",
            )


def _rule_zone_descriptions(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    for z in design.zones:
        desc = (z.location or "").strip()
        if not desc:
            yield Issue(
                code="zone.blank_desc", severity="error", tab=TAB_ZONES,
                ref=f"zone:{z.number}",
                message=f"Z{z.number} has no description (use SPARE if unused)",
            )
        elif _PLACEHOLDER_RE.match(desc):
            yield Issue(
                code="zone.new_placeholder", severity="error", tab=TAB_ZONES,
                ref=f"zone:{z.number}",
                message=f"Z{z.number} is still the 'NEW' placeholder",
            )
        elif "LOCATION NEEDS REVIEW" in desc.upper():
            yield Issue(
                code="zone.location_review", severity="warning", tab=TAB_ZONES,
                ref=f"zone:{z.number}",
                message=f"Z{z.number} needs its sensor location reviewed",
            )
        elif desc.upper() == "SPARE" and desc != "SPARE":
            yield Issue(
                code="zone.spare_case", severity="error", tab=TAB_ZONES,
                ref=f"zone:{z.number}",
                message=f"Z{z.number}: '{desc}' must be uppercase SPARE",
            )


def _rule_rsp_hyphen(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    def check(text: Optional[str], tab: str, ref: str, where: str) -> Iterator[Issue]:
        for m in _RSP_UNHYPHENATED_RE.finditer(text or ""):
            yield Issue(
                code="naming.rsp_hyphen", severity="error", tab=tab, ref=ref,
                message=f"{where}: 'RSP {m.group(1)}' should be 'RSP-{m.group(1)}'",
            )

    for sp in design.splitters:
        for i, out in enumerate(sp.outputs):
            yield from check(out, TAB_SPLITTERS, f"splitter:{sp.id}",
                             f"{sp.id} output {i + 1}")
    for z in design.zones:
        # Supervisory descriptions legitimately reference 'PS-N', never 'RSP N';
        # still scan them — a hand-typed 'RSP 3' in any description is the bug.
        yield from check(z.location, TAB_ZONES, f"zone:{z.number}", f"Z{z.number}")


def _rule_capacity(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    # Belt-and-braces: adds are guarded at the source (hardware.py), but a
    # session file could arrive over-cap.
    from hardware import (MAX_EXPANDERS, MAX_KEYPADS, MAX_LX_SPLITTERS,
                          MAX_SPLITTERS_PER_TYPE)
    if len(design.rsps) > MAX_EXPANDERS:
        yield Issue(
            code="capacity.exceeded", severity="error", tab=TAB_POWER, ref=None,
            message=f"{len(design.rsps)} expanders — the worksheet template "
                    f"supports at most {MAX_EXPANDERS}",
        )
    for stype in ("LX", "KP"):
        n = sum(1 for s in design.splitters if s.splitter_type == stype)
        limit = MAX_LX_SPLITTERS if stype == "LX" else MAX_SPLITTERS_PER_TYPE
        if n > limit:
            yield Issue(
                code="capacity.exceeded", severity="error", tab=TAB_SPLITTERS,
                ref=None,
                message=f"{n} {stype} splitters — the splitter sheet fits at "
                        f"most {limit}",
            )
    if len(design.keypads) > MAX_KEYPADS:
        yield Issue(
            code="capacity.exceeded", severity="error", tab=TAB_KEYPADS, ref=None,
            message=f"{len(design.keypads)} keypads — the keypad sheet fits at "
                    f"most {MAX_KEYPADS}",
        )


def _rule_keypad_sources(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    for kp in design.keypads:
        if not (kp.source or "").strip():
            yield Issue(
                code="keypad.source_missing", severity="error", tab=TAB_KEYPADS,
                ref=f"keypad:{kp.number}",
                message=f"KEYPAD #{kp.number} has no source (its feed was "
                        "removed or never set) — pick MSP or a splitter",
            )


def _rule_conflicts(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    for c in design.conflicts:
        kind_tab = TAB_SPLITTERS if getattr(c, "kind", "") == "RSP" else TAB_KEYPADS
        yield Issue(
            code="conflicts.unresolved", severity="error", tab=kind_tab,
            ref=f"conflict:{getattr(c, 'kind', '?')}:{getattr(c, 'number', '?')}",
            message=f"Unresolved source conflict: {getattr(c, 'label', 'location')}",
        )


def _rule_import_notes(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    for idx, note in enumerate(design.import_notes):
        text = (note or "").strip()
        if not text:
            continue
        yield Issue(
            code="import.note", severity="warning", tab=TAB_SPLITTERS,
            ref=f"import_note:{idx}",
            message=text,
        )


def _rule_topology_confirmed(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    if ctx.get("topology_confirmed"):
        return
    # Auto-derived wiring is a guess and must be reviewed; riser-extracted
    # wiring is trustworthy but a review is still encouraged.
    severity = "error" if design.topology_source == "auto-derived" else "warning"
    guidance = {
        "riser": " (read from the source riser — review is encouraged)",
        "auto-derived": " (auto-derived — must be checked against the riser)",
        "manual": " (authored here — mark it reviewed when complete)",
    }.get(design.topology_source, "")
    yield Issue(
        code="topology.unconfirmed", severity=severity, tab=TAB_SPLITTERS,
        ref=None,
        message="Splitter wiring has not been marked as reviewed" + guidance,
    )


def _rule_duplicate_ports(design: DMPDesign, ctx: dict) -> Iterator[Issue]:
    outgoing = Counter(edge.source for edge in design.connections)
    incoming = Counter(edge.target for edge in design.connections)
    for port, count in outgoing.items():
        if count > 1:
            yield Issue(
                code="topology.duplicate_port", severity="error",
                tab=TAB_SPLITTERS, ref=None,
                message=f"{port.device_id} {port.port_id} has {count} outgoing connections",
            )
    for port, count in incoming.items():
        if count > 1:
            yield Issue(
                code="topology.duplicate_port", severity="error",
                tab=TAB_SPLITTERS, ref=None,
                message=f"{port.device_id} {port.port_id} has {count} incoming connections",
            )


RULES: list[Callable[[DMPDesign, dict], Iterator[Issue]]] = [
    _rule_site_required,
    _rule_zone_descriptions,
    _rule_rsp_hyphen,
    _rule_capacity,
    _rule_keypad_sources,
    _rule_conflicts,
    _rule_import_notes,
    _rule_topology_confirmed,
]

GENERATION_RULES: list[Callable[[DMPDesign, dict], Iterator[Issue]]] = [
    _rule_duplicate_ports,
]


# -------- entry points --------

def worksheet_readiness_issues(design: DMPDesign, session) -> list[Issue]:
    """Explain worksheet review needs without blocking drawing/editing/export."""
    ctx = {"topology_confirmed": session.topology_confirmed}
    issues = [replace(issue, severity="warning")
              for rule in (_rule_site_required, _rule_topology_confirmed)
              for issue in rule(design, ctx)]
    if not design.rsps:
        issues.append(Issue(
            "worksheet.no_rsps", "warning", TAB_POWER, None,
            "No RSPs have been added — the worksheet will have no installed RSPs.",
        ))
    if not design.zones and not design.master_zones:
        issues.append(Issue(
            "worksheet.no_zones", "warning", TAB_ZONES, None,
            "No zones have been added — the worksheet will have no design zones.",
        ))
    return issues


def remotelink_readiness_issues(design: DMPDesign,
                              config: RemoteLinkConfig) -> list[Issue]:
    """Check hard account/staging requirements and existing programming warnings.

    Master synchronization follows the export's normalization boundary on an
    isolated design. Editable-only and Master-only projects use the same staging
    filter as the XML builder; readiness never materializes data in the editor.
    """
    from session import sync_master_zones
    from rl_injector.schema import build_staging_account

    resolved = resolve_config(config, design)
    issues = []
    if not resolved.account_num.isdigit():
        issues.append(Issue(
            "remotelink.account_numeric", "error", TAB_REMOTELINK,
            "field:account_num",
            "Enter a numeric RemoteLink account number or numeric SITE local code.",
        ))
    snapshot = copy.deepcopy(design)
    sync_master_zones(snapshot)
    account = build_staging_account(snapshot, resolved.account_num, resolved.receiver_num)
    if not account.zones:
        issues.append(Issue(
            "remotelink.no_installed_zones", "error", TAB_POWER, None,
            "Add an RSP with installed zones before generating a RemoteLink account.",
        ))
    issues.extend(Issue(problem.code, "warning", TAB_REMOTELINK,
                        problem.ref, problem.message)
                  for problem in validate_config(config, design))
    return issues


def validate_design(design: DMPDesign, *, topology_confirmed: bool = False,
                    remotelink: RemoteLinkConfig | None = None,
                    for_generation: bool = False) -> list[Issue]:
    ctx = {"topology_confirmed": topology_confirmed}
    issues: list[Issue] = []
    for rule in RULES:
        issues.extend(rule(design, ctx))
    if remotelink is not None:
        issues.extend(
            Issue(
                code=problem.code,
                severity="warning",
                tab=TAB_REMOTELINK,
                ref=problem.ref,
                message=problem.message,
            )
            for problem in validate_config(remotelink, design)
        )
    if for_generation:
        for rule in GENERATION_RULES:
            issues.extend(rule(design, ctx))
    return issues


def errors(issues: list[Issue]) -> list[Issue]:
    return [i for i in issues if i.severity == "error"]


def badge_counts(issues: list[Issue]) -> dict[str, int]:
    """Error count per tab, for the editor's status-bar summary."""
    counts: dict[str, int] = {}
    for issue in errors(issues):
        counts[issue.tab] = counts.get(issue.tab, 0) + 1
    return counts


def badge_counts_by_severity(issues: list[Issue]) -> dict[str, dict[str, int]]:
    """{tab: {"error": n, "warning": m}} — drives the tab-bar badges.

    The tab strip distinguishes the two severities (an error count pill vs. a
    warning glyph), which the error-only badge_counts() can't express. Tabs
    with nothing to report are omitted.
    """
    counts: dict[str, dict[str, int]] = {}
    for issue in issues:
        if issue.severity not in ("error", "warning"):
            continue
        bucket = counts.setdefault(issue.tab, {"error": 0, "warning": 0})
        bucket[issue.severity] += 1
    return counts


def finalize_ok(issues: list[Issue]) -> bool:
    return not errors(issues)
