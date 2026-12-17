"""SPLITTERS / KEYPADS / RSP/POWER tabs of the project editor.

Form-style editors over the corresponding DMPDesign lists, including
post-CAD hardware changes: each tab can add and remove its hardware
(hardware.py owns the rules; tabs own the dialogs/cards). Structure changes
flow through on_structure_change so the editor can refresh sibling tabs —
a new expander must appear in the ZONES grid and splitter output menus.

The SPLITTERS tab also absorbs the two old pre-generation modal dialogs:
unresolved source-data conflicts render as banner cards (deferrable — they
block finalize, not editing), and splitter wiring is permanently editable
with a 'reviewed' checkbox feeding the topology.unconfirmed rule.

Beside the wiring cards sits the topology panel: a read-only tree derived
purely from the design (splitter inputs/outputs, RSPs, keypads, the XR550
location) so a tech can verify at a glance what the cards *mean* — which
splitter hangs off which bus, what each port feeds, what's still spare.
It owns no state; build_topology() is a pure function over DMPDesign and is
re-run whenever a value the tree actually shows has changed.
"""

from __future__ import annotations

import contextlib
import re
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import messagebox
from typing import Callable

import customtkinter as ctk

import theme
from hardware import (
    HardwareError,
    MAX_KEYPADS,
    add_expander,
    add_keypad,
    add_splitter,
    existing_locations,
    remove_expander,
    remove_keypad,
    remove_splitter,
    renumber_expander,
    renumber_expanders,
    renumber_splitter,
)
from session import Session, renumber_session_keypad
from rl_injector.rl_config import (
    KEYPAD_DEFAULT_DISPLAY_AREAS,
    KEYPAD_DEVICE_TYPES,
    effective_keypad,
    reconcile_keypads,
)
from splitter_order import lx_bus_number as _lx_bus_number, ordered_splitters
from riser_model import DevicePortRef
from topology_service import (
    TopologyError,
    set_keypad_source,
    set_splitter_input,
    set_splitter_output,
)
from ui_widgets import (
    AutocompleteEntry,
    Card,
    Chip,
    SearchableComboBox,
    SectionLabel,
    accent_outline_button,
    attach_tooltip,
    flash,
    primary_button,
    remove_button,
    secondary_button,
)


def auto_hide_scrollbar(scrollframe: ctk.CTkScrollableFrame) -> None:
    """Show a CTkScrollableFrame's scrollbar only when its content overflows.

    CustomTkinter renders the scrollbar trough permanently; on a roomy window
    an un-scrollable panel reads as a random empty toolbar.

    The `_busy` guard is load-bearing, not defensive tidiness. CTkScrollbar.set()
    calls _draw(), and _draw() calls update_idletasks() — which drains the very
    <Configure> events that gridding the scrollbar just queued, re-entering this
    handler. Without the guard the cycle set → _draw → update_idletasks → set
    never terminates and the app hangs hard (seen on the pre-generate sheet as
    soon as it had enough issues to need scrolling).
    """
    scrollbar = scrollframe._scrollbar
    canvas = scrollframe._parent_canvas
    state = {"busy": False}

    def update(_event=None):
        if state["busy"]:
            return
        state["busy"] = True
        try:
            _apply()
        finally:
            state["busy"] = False

    def _apply():
        fits = scrollframe.winfo_reqheight() <= canvas.winfo_height() + 1
        managed = bool(scrollbar.winfo_manager())
        if fits and managed:
            scrollbar.grid_remove()
        elif not fits and not managed:
            scrollbar.grid()

    scrollframe.bind("<Configure>", update, add="+")
    canvas.bind("<Configure>", update, add="+")
    update()


# ------------------------------------------------------------------ #
# Topology model (pure — no Tk)                                         #
# ------------------------------------------------------------------ #
#
# Everything below the dataclasses is deliberately widget-free: it is the
# part that has to be right in the field (cycles, orphans, hand-typed
# values), so it is testable without a display, and the panel can compare
# two builds for equality to decide whether a repaint is even needed.

@dataclass
class TopoNode:
    """One row of the tree.

    kind: "splitter" | "rsp" | "keypad" | "spare" | "link" | "missing" | "other"
    ref:  the splitter id a click should jump to ("" when not applicable).
    """
    kind: str
    label: str
    meta: str = ""
    ref: str = ""
    children: list["TopoNode"] = field(default_factory=list)


@dataclass
class TopoGroup:
    """A bus (or the UNLINKED catch-all) and the splitters hanging off it."""
    label: str
    nodes: list[TopoNode] = field(default_factory=list)


@dataclass
class Topology:
    root_label: str = "XR550 PANEL"
    root_meta: str = ""
    groups: list[TopoGroup] = field(default_factory=list)


_BUS_RE = re.compile(r"^\s*(\d+)\s*BUS\b")
_RSP_RE = re.compile(r"^RSP[\s\-_]*(\d+)$", re.I)
_KEYPAD_RE = re.compile(r"^KEYPAD\s*#?\s*(\d+)$", re.I)
_GROUP_NUM_RE = re.compile(r"^(\d+) BUS")

_UNLINKED = "UNLINKED"


def _first_input(splitter) -> str:
    """The splitter's live input string — the same value the card's IN row edits."""
    return next((v for v in (splitter.inputs or {}).values() if v and v.strip()), "")


def _bus_label(text: str) -> str:
    """Group heading for a bus-feed input string."""
    up = text.upper()
    if "KEYPAD BUS" in up:
        return "KEYPAD BUS"
    match = _BUS_RE.match(up)
    if match:
        return f"{match.group(1)} BUS (LX)"
    # Hand-typed or legacy wording we don't recognise: still a panel feed,
    # just not one of the named buses.
    return "PANEL BUS"


def _classify_input(text: str, by_id: dict) -> tuple[str, str]:
    """("bus", label) | ("splitter", upstream id) | ("orphan", raw text).

    "From <id>" naming a splitter that no longer exists is an orphan, not a
    parent — removal cascades reset outputs but a hand-typed input survives.
    """
    value = (text or "").strip()
    if not value:
        return ("orphan", "")
    if value[:5].lower() == "from ":
        ref = value[5:].strip()
        if ref in by_id:
            return ("splitter", ref)
        return ("orphan", value)
    return ("bus", _bus_label(value))


def _zone_range(rsp) -> str:
    return f"Z{min(rsp.zones)}–Z{max(rsp.zones)}" if rsp.zones else ""


def _group_sort_key(label: str) -> tuple[int, int]:
    match = _GROUP_NUM_RE.match(label)
    if match:
        return (0, int(match.group(1)))
    if label == "KEYPAD BUS":
        return (1, 0)
    return (2, 0)


def build_topology(design) -> Topology:
    """Derive the whole tree from the design. No state, no side effects.

    Splitters whose input names a bus hang off that bus group; a splitter
    whose input is "From X" hangs under X. Anything a bus can't reach —
    orphans, blank inputs, mutual A→B/B→A cycles — lands under UNLINKED, so
    every splitter is rendered exactly once and none silently vanishes.
    """
    splitters = list(getattr(design, "splitters", None) or [])
    rsps = {r.number: r for r in (getattr(design, "rsps", None) or [])}
    keypads = {k.number: k for k in (getattr(design, "keypads", None) or [])}
    by_id = {s.id: s for s in splitters}
    parents = {s.id: _classify_input(_first_input(s), by_id) for s in splitters}

    # The one guard that keeps a mis-wired job from hanging the app: a
    # splitter is expanded at most once for the whole build, so no descent
    # can revisit a node and no cycle can recurse.
    emitted: set[str] = set()

    def leaf(text: str, owner_id: str) -> TopoNode:
        value = (text or "").strip()
        if not value or value.lower() == "spare":
            return TopoNode("spare", "Spare")
        if value[:3].lower() == "to ":
            ref = value[3:].strip()
            target = by_id.get(ref)
            if target is None:
                return TopoNode("missing", value)
            if parents.get(ref) == ("splitter", owner_id) and ref not in emitted:
                return expand(target)
            # The target lives elsewhere in the tree (its own input says so),
            # or we already drew it: show the link, don't duplicate the node.
            return TopoNode("link", f"To {ref}", ref=ref)
        match = _RSP_RE.match(value)
        if match:
            number = int(match.group(1))
            rsp = rsps.get(number)
            return TopoNode("rsp", f"RSP-{number}",
                            meta=_zone_range(rsp) if rsp else "not in design")
        match = _KEYPAD_RE.match(value)
        if match:
            number = int(match.group(1))
            keypad = keypads.get(number)
            return TopoNode("keypad", f"KEYPAD #{number}",
                            meta=(keypad.location or "") if keypad
                                 else "not in design")
        return TopoNode("other", value)

    def expand(splitter) -> TopoNode:
        emitted.add(splitter.id)          # before descending — self-links too
        node = TopoNode("splitter", splitter.id, ref=splitter.id)
        for raw in (splitter.outputs or []):
            node.children.append(leaf(raw, splitter.id))
        # A downstream splitter whose input claims this parent but which the
        # parent's own outputs never mention still belongs here.
        for other in splitters:
            if other.id not in emitted and \
                    parents.get(other.id) == ("splitter", splitter.id):
                node.children.append(expand(other))
        return node

    groups: dict[str, list[TopoNode]] = {}
    for splitter in splitters:
        kind, value = parents[splitter.id]
        if kind == "bus" and splitter.id not in emitted:
            groups.setdefault(value, []).append(expand(splitter))

    ordered = [TopoGroup(label, groups[label])
               for label in sorted(groups, key=_group_sort_key)]

    # Whatever no bus reached. Expanding in design order means a cycle's
    # first member becomes the visible root and the rest hang under it.
    unlinked = [expand(s) for s in splitters if s.id not in emitted]
    if unlinked:
        ordered.append(TopoGroup(_UNLINKED, unlinked))

    site = getattr(design, "site_info", None)
    return Topology(root_label="XR550 PANEL",
                    root_meta=(getattr(site, "xr550_location", "") or ""),
                    groups=ordered)


# ------------------------------------------------------------------ #
# Local styling helpers                                                 #
# ------------------------------------------------------------------ #
#
# CTkOptionMenu has no border_* options, so the spec's bordered dropdowns
# are a 1px-border frame wrapping a borderless menu whose fill matches the
# frame. The tone table below drives both halves.
# (fill, text, border)
_MENU_TONES = {
    "connected": (theme.SURFACE, theme.TEXT, theme.BORDER_STRONG),
    "link": (theme.ACCENT_TINT, theme.ACCENT, theme.ACCENT),
    "spare": (theme.SURFACE_CHIP, theme.TEXT_TERTIARY, theme.BORDER),
}


def _menu_tone(value: str) -> str:
    text = (value or "").strip()
    if not text or text.lower() in ("spare", "— select source —"):
        return "spare"
    if text[:3].lower() == "to ":
        return "link"
    return "connected"


def _style_menu(holder: ctk.CTkFrame, menu, tone: str) -> None:
    fill, fg, border = _MENU_TONES[tone]
    holder.configure(fg_color=fill, border_color=border)
    menu.configure(fg_color=fill, button_color=fill, text_color=fg)


def _bordered_menu(parent, values, command, *, tone: str,
                   width: int = 108) -> tuple[ctk.CTkFrame, ctk.CTkOptionMenu]:
    """A h26 dropdown with a state-carrying border. Returns (holder, menu)."""
    fill, fg, border = _MENU_TONES[tone]
    holder = ctk.CTkFrame(parent, fg_color=fill, border_width=1,
                          border_color=border,
                          corner_radius=theme.RADIUS["control"])
    menu = ctk.CTkOptionMenu(
        holder, values=values, width=width,
        height=theme.HEIGHT["control"] - 2,
        corner_radius=theme.RADIUS["control"],
        fg_color=fill, button_color=fill,
        button_hover_color=theme.HOVER_SUBTLE, text_color=fg,
        font=theme.ui_font(theme.SIZE["chip"]),
        dropdown_fg_color=theme.SURFACE, dropdown_text_color=theme.TEXT,
        dropdown_hover_color=theme.HOVER_SUBTLE,
        dropdown_font=theme.ui_font(theme.SIZE["chip"]),
        command=command,
    )
    menu.pack(fill="x", padx=1, pady=1)
    return holder, menu


def _bordered_searchable_menu(parent, values, command, *, tone: str,
                              width: int = 108):
    """Searchable counterpart to _bordered_menu with the same visual recipe."""
    fill, fg, border = _MENU_TONES[tone]
    holder = ctk.CTkFrame(parent, fg_color=fill, border_width=1,
                          border_color=border,
                          corner_radius=theme.RADIUS["control"])
    menu = SearchableComboBox(
        holder, values=values, width=width,
        height=theme.HEIGHT["control"] - 2,
        corner_radius=theme.RADIUS["control"], border_width=0,
        fg_color=fill, button_color=fill,
        button_hover_color=theme.HOVER_SUBTLE, text_color=fg,
        font=theme.ui_font(theme.SIZE["chip"]),
        dropdown_fg_color=theme.SURFACE, dropdown_text_color=theme.TEXT,
        dropdown_hover_color=theme.HOVER_SUBTLE,
        dropdown_font=theme.ui_font(theme.SIZE["chip"]),
        command=command,
    )
    menu.pack(fill="x", padx=1, pady=1)
    return holder, menu


def _styled_checkbox(parent, text: str, variable, command, *,
                     accent=None, text_color=None) -> ctk.CTkCheckBox:
    """A 17px checkbox in the app's palette — the spec's only checkbox recipe."""
    accent = accent or theme.ACCENT
    return ctk.CTkCheckBox(
        parent, text=text, variable=variable, command=command,
        width=17, checkbox_width=17, checkbox_height=17,
        corner_radius=theme.RADIUS["tag"], border_width=2,
        fg_color=accent, hover_color=accent, border_color=accent,
        checkmark_color=theme.ON_ACCENT,
        text_color=text_color or theme.TEXT,
        font=theme.ui_font(theme.SIZE["chip"], "bold"),
    )


def _styled_radio(parent, text: str, variable, value) -> ctk.CTkRadioButton:
    return ctk.CTkRadioButton(
        parent, text=text, variable=variable, value=value,
        radiobutton_width=17, radiobutton_height=17, border_width_checked=5,
        fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
        border_color=theme.BORDER_STRONG, text_color=theme.TEXT,
        font=theme.ui_font(theme.SIZE["chip"]),
    )


def _styled_entry(parent, **kw) -> ctk.CTkEntry:
    kw.setdefault("height", theme.HEIGHT["control"] + 2)
    kw.setdefault("corner_radius", theme.RADIUS["button"])
    kw.setdefault("border_width", 1)
    kw.setdefault("border_color", theme.BORDER_STRONG)
    kw.setdefault("fg_color", theme.SURFACE)
    kw.setdefault("text_color", theme.TEXT)
    kw.setdefault("font", theme.ui_font(theme.SIZE["chip"]))
    return ctk.CTkEntry(parent, **kw)


def _empty_note(parent, text: str) -> ctk.CTkLabel:
    return ctk.CTkLabel(parent, text=text, text_color=theme.TEXT_TERTIARY,
                        font=theme.ui_font(theme.SIZE["chip"]))


# ------------------------------------------------------------------ #
# Add-hardware dialogs (shared)                                         #
# ------------------------------------------------------------------ #

def _dialog_shell(root, title: str) -> ctk.CTkToplevel:
    win = ctk.CTkToplevel(root)
    win.title(title)
    win.transient(root)
    win.grab_set()
    win.resizable(False, False)
    win.configure(fg_color=theme.APP_BG)
    return win


def _dialog_title(win, text: str) -> None:
    ctk.CTkLabel(win, text=text, text_color=theme.TEXT,
                 font=theme.ui_font(theme.SIZE["body"], "bold"),
                 ).pack(anchor="w", padx=20, pady=(16, 8))


def _dialog_buttons(win, confirm_text: str, on_confirm) -> None:
    row = ctk.CTkFrame(win, fg_color="transparent")
    row.pack(fill="x", padx=20, pady=(8, 16))
    row.columnconfigure(0, weight=1)
    row.columnconfigure(1, weight=1)
    secondary_button(row, "Cancel",
                     lambda: (win.grab_release(), win.destroy()),
                     ).grid(row=0, column=0, sticky="ew", padx=(0, 6))
    primary_button(row, confirm_text, on_confirm,
                   ).grid(row=0, column=1, sticky="ew", padx=(6, 0))


def prompt_add_expander(root, session: Session, on_done) -> ctk.CTkToplevel:
    win = _dialog_shell(root, "Add expander")
    _dialog_title(win, "Add a 714 expander (RSP + power supply + zone block)")

    model_var = tk.StringVar(value="714-16")
    for model, label in [("714-16", "714-16  (16 points)"),
                         ("714-8", "714-8  (8 points)")]:
        _styled_radio(win, label, model_var, model).pack(anchor="w", padx=28, pady=3)

    loc = AutocompleteEntry(win, lambda: existing_locations(session.design),
                            width=320, height=theme.HEIGHT["button"],
                            placeholder_text="Location (e.g. BLDG A 1ST FLR IDF)")
    loc.pack(padx=20, pady=(10, 0))

    def confirm():
        try:
            add_expander(session.design, model_var.get(),
                         loc.get().strip() or None)
        except HardwareError as exc:
            messagebox.showerror("Can't add expander", str(exc), parent=win)
            return
        win.grab_release()
        win.destroy()
        on_done()

    _dialog_buttons(win, "Add expander", confirm)
    return win


def prompt_add_splitter(root, session: Session, on_done) -> ctk.CTkToplevel:
    win = _dialog_shell(root, "Add splitter")
    _dialog_title(win, "Add a 710 splitter-repeater")

    type_var = tk.StringVar(value="LX")
    for stype, label in [("LX", "LX bus  (710-LX500–900-N — RSP feeds)"),
                         ("KP", "KP bus  (710-KP-N — keypad feeds)")]:
        _styled_radio(win, label, type_var, stype).pack(anchor="w", padx=28, pady=3)

    bus_row = ctk.CTkFrame(win, fg_color="transparent")
    ctk.CTkLabel(bus_row, text="LX bus", text_color=theme.TEXT,
                 font=theme.ui_font(theme.SIZE["chip"])).pack(side="left", padx=(0, 12))
    bus_holder, bus_menu = _bordered_menu(
        bus_row, ["500", "600", "700", "800", "900"], None,
        tone="connected", width=108)
    bus_holder.pack(side="left")
    bus_row.pack(anchor="w", padx=28, pady=(8, 0))

    loc = AutocompleteEntry(win, lambda: existing_locations(session.design),
                            width=320, height=theme.HEIGHT["button"],
                            placeholder_text="Location")
    loc.pack(padx=20, pady=(10, 0))

    def update_bus_picker(*_):
        if type_var.get() == "LX":
            bus_row.pack(anchor="w", padx=28, pady=(8, 0), before=loc)
        else:
            bus_row.pack_forget()

    type_var.trace_add("write", update_bus_picker)

    def confirm():
        try:
            add_splitter(session.design, type_var.get(), loc.get().strip() or None,
                         lx_bus=bus_menu.get())
        except HardwareError as exc:
            messagebox.showerror("Can't add splitter", str(exc), parent=win)
            return
        win.grab_release()
        win.destroy()
        on_done()

    _dialog_buttons(win, "Add splitter", confirm)
    return win


def _keypad_source_choices(session: Session) -> list[str]:
    # Keypads ride the KP bus: fed straight from the panel (MSP) or from a
    # KP-type splitter output.
    return ["MSP"] + [s.id for s in session.design.splitters
                      if s.splitter_type == "KP"]


def _graph_signature(design) -> tuple:
    return tuple((edge.id, edge.source, edge.target, edge.cable_type,
                  edge.status, edge.quantity, edge.custom_label)
                 for edge in design.connections)


def _wiring_device_numbers(design, pattern: re.Pattern) -> set[int]:
    """Device numbers named by riser edges or their legacy output tokens."""
    numbers: set[int] = set()
    for edge in design.connections:
        for ref in (edge.source, edge.target):
            match = pattern.fullmatch(ref.device_id or "")
            if match:
                numbers.add(int(match.group(1)))
    for splitter in design.splitters:
        for output in splitter.outputs or []:
            match = pattern.fullmatch((output or "").strip())
            if match:
                numbers.add(int(match.group(1)))
    return numbers


def prompt_add_keypad(root, session: Session, on_done) -> ctk.CTkToplevel:
    win = _dialog_shell(root, "Add keypad")
    _dialog_title(win, "Add a keypad")

    loc = AutocompleteEntry(win, lambda: existing_locations(session.design),
                            width=320, height=theme.HEIGHT["button"],
                            placeholder_text="Location")
    loc.pack(padx=20, pady=(2, 8))

    holder, source_menu = _bordered_menu(
        win, _keypad_source_choices(session), None,
        tone="connected", width=318)
    holder.pack(padx=20)

    ctk.CTkLabel(
        win, text="The first keypad fed directly from MSP is the service keypad.",
        text_color=theme.TEXT_TERTIARY, justify="left", wraplength=318,
        font=theme.ui_font(theme.SIZE["chip"]),
    ).pack(anchor="w", padx=20, pady=(8, 0))

    def confirm():
        keypad = None
        try:
            keypad = add_keypad(session.design, loc.get().strip() or None)
            set_keypad_source(session.design, keypad.number, source_menu.get())
        except (HardwareError, TopologyError) as exc:
            if keypad is not None and keypad in session.design.keypads:
                session.design.keypads.remove(keypad)
            messagebox.showerror("Can't add keypad", str(exc), parent=win)
            return
        win.grab_release()
        win.destroy()
        on_done()

    _dialog_buttons(win, "Add keypad", confirm)
    return win


# ------------------------------------------------------------------ #
# SPLITTERS                                                             #
# ------------------------------------------------------------------ #

CARDS_COLUMN_WIDTH = 440


class SplittersTab(ctk.CTkFrame):
    """Wiring cards on the left, the derived topology tree on the right."""

    def __init__(self, master, session: Session, on_change,
                 on_structure_change=None, on_hardware_change=None, *,
                 on_navigate: Callable[[str], None] | None = None):
        super().__init__(master, fg_color="transparent")
        self.session = session
        self.on_change = on_change
        self.on_structure_change = on_structure_change or on_change
        # Removals route through here so the editor can report cascade fallout;
        # falls back to a plain mutate + structure-refresh when unset.
        self.on_hardware_change = on_hardware_change or (
            lambda mutate: (mutate(), self.on_structure_change()))
        # Set by the editor to its tab-switcher; the topology leaves use it to
        # send the tech to the tab that owns the device they clicked.
        self.on_navigate = on_navigate

        self._cards: dict[str, ctk.CTkFrame] = {}
        self._bus_filter = "ALL"
        self._cards_scroll_job: str | None = None
        self._topology: Topology | None = None
        self._topo_after: str | None = None

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # Conflict + review banners span both panes: they describe the tab,
        # not one column, and they must not scroll away with the cards.
        self.top = ctk.CTkFrame(self, fg_color="transparent")
        self.top.grid(row=0, column=0, sticky="ew")
        self.top.columnconfigure(0, weight=1)

        panes = ctk.CTkFrame(self, fg_color="transparent")
        panes.grid(row=1, column=0, sticky="nsew", pady=(theme.PAD["md"], 0))
        panes.columnconfigure(0, weight=0, minsize=CARDS_COLUMN_WIDTH)
        panes.columnconfigure(1, weight=1)
        panes.rowconfigure(0, weight=1)

        self.body = ctk.CTkScrollableFrame(panes, fg_color="transparent",
                                           width=CARDS_COLUMN_WIDTH)
        self.body.grid(row=0, column=0, sticky="nsew",
                       padx=(0, theme.PAD["md"]))
        self.body.columnconfigure(0, weight=1)
        auto_hide_scrollbar(self.body)

        self._build_topology_panel(panes)
        self.refresh()

    # ---- topology panel shell ----

    def _build_topology_panel(self, parent) -> None:
        card = Card(parent)
        card.grid(row=0, column=1, sticky="nsew")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(2, weight=1)
        SectionLabel(card, "Topology").grid(
            row=0, column=0, sticky="w", padx=theme.PAD["md"],
            pady=(theme.PAD["md"], 0))
        ctk.CTkLabel(card, text="click a node to jump to its card",
                     text_color=theme.TEXT_TERTIARY, anchor="w",
                     font=theme.ui_font(theme.SIZE["meta"])).grid(
            row=1, column=0, sticky="w", padx=theme.PAD["md"], pady=(1, 6))
        self._topo_body = ctk.CTkScrollableFrame(card, fg_color="transparent")
        self._topo_body.grid(row=2, column=0, sticky="nsew",
                             padx=(theme.PAD["sm"], theme.PAD["xs"]),
                             pady=(0, theme.PAD["sm"]))
        self._topo_body.columnconfigure(0, weight=1)
        auto_hide_scrollbar(self._topo_body)

    # ---- full refresh ----

    def refresh(self):
        for w in self.top.winfo_children():
            w.destroy()

        row = 0
        for conflict in [c for c in self.session.design.conflicts
                         if getattr(c, "kind", "") == "RSP"]:
            self._build_conflict_banner(conflict).grid(
                row=row, column=0, sticky="ew", pady=(0, theme.PAD["sm"]))
            row += 1
        for note in list(self.session.design.import_notes):
            if not (note or "").strip():
                continue
            self._build_import_note_banner(note).grid(
                row=row, column=0, sticky="ew", pady=(0, theme.PAD["sm"]))
            row += 1
        self._build_header_row().grid(row=row, column=0, sticky="ew")
        self._refresh_cards()
        self._rebuild_topology(force=True)

    def _ordered_splitters(self):
        """Numeric display order only; never reorder the shared topology."""
        return ordered_splitters(self.session.design.splitters)

    def _refresh_cards(self, *, reset_scroll=False):
        canvas = self.body._parent_canvas
        position = 0.0 if reset_scroll else canvas.yview()[0]
        if self._cards_scroll_job is not None:
            self.after_cancel(self._cards_scroll_job)
        for w in self.body.winfo_children():
            w.destroy()
        self._cards.clear()
        splitters = [s for s in self._ordered_splitters()
                     if self._bus_filter == "ALL"
                     or s.splitter_type.upper() == self._bus_filter]
        if not splitters:
            text = ("No splitters in this design." if self._bus_filter == "ALL"
                    else f"No {self._bus_filter} splitters in this design.")
            _empty_note(self.body, text).grid(
                row=0, column=0, pady=24)
        else:
            for i, splitter in enumerate(splitters):
                card = self._build_splitter_card(splitter)
                card.grid(row=i, column=0, sticky="ew", pady=(0, theme.PAD["sm"]))
                self._cards[splitter.id] = card

        def restore_scroll():
            self._cards_scroll_job = None
            canvas.yview_moveto(position)

        # Let Tk finish layout without synchronously pumping nested callbacks.
        self._cards_scroll_job = self.after_idle(restore_scroll)

    def _set_filter(self, value):
        if value not in ("ALL", "LX", "KP") or value == self._bus_filter:
            return
        self._bus_filter = value
        self._filter_control.set(value)
        self._refresh_cards(reset_scroll=True)

    # ---- conflict banners ----

    def _build_conflict_banner(self, conflict) -> ctk.CTkFrame:
        card = Card(self.top, fg_color=theme.BANNER_BG,
                    border_color=theme.BANNER_BORDER, corner_radius=9)
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card, text=f"⚠  The CAD prints disagree: {conflict.label}",
            font=theme.ui_font(theme.SIZE["chip"], "bold"),
            text_color=theme.BANNER_TEXT, anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))

        value_var = tk.StringVar(value=conflict.options[0][0])
        r = 1
        for value, source in conflict.options:
            _styled_radio(card, f"{value}    ({source})", value_var, value).grid(
                row=r, column=0, sticky="w", padx=22, pady=2)
            r += 1
        custom = _styled_entry(card,
                               placeholder_text="…or type the correct value")
        custom.grid(row=r, column=0, sticky="ew", padx=22, pady=(4, 6))

        def resolve():
            from generate_dmp_ws import apply_location_conflict
            chosen = custom.get().strip() or value_var.get()
            apply_location_conflict(self.session.design, conflict, chosen)
            self.session.design.conflicts.remove(conflict)
            self.on_change()
            self.refresh()

        primary_button(card, "Use this value", resolve,
                       height=theme.HEIGHT["button_md"], width=140).grid(
            row=r + 1, column=0, sticky="w", padx=22, pady=(0, 10))
        return card

    def _build_import_note_banner(self, note: str) -> ctk.CTkFrame:
        card = Card(self.top, fg_color=theme.BANNER_BG,
                    border_color=theme.BANNER_BORDER, corner_radius=9)
        card.columnconfigure(1, weight=1)
        ctk.CTkLabel(
            card, text="⚠", text_color=theme.BANNER_TEXT,
            font=theme.ui_font(theme.SIZE["body"], "bold"),
        ).grid(row=0, column=0, sticky="nw", padx=(14, theme.PAD["sm"]), pady=10)
        ctk.CTkLabel(
            card, text=note, text_color=theme.BANNER_TEXT, anchor="w",
            justify="left", wraplength=620,
            font=theme.ui_font(theme.SIZE["chip"], "bold"),
        ).grid(row=0, column=1, sticky="ew", pady=10)

        def dismiss():
            if note in self.session.design.import_notes:
                self.session.design.import_notes.remove(note)
                self.on_change()
                self.refresh()

        secondary_button(
            card, "Dismiss", dismiss,
            height=theme.HEIGHT["button_sm"], width=86,
        ).grid(row=0, column=2, sticky="e", padx=(theme.PAD["md"], 14), pady=8)
        return card

    # ---- header: review banner + add button ----

    def _build_header_row(self) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(self.top, fg_color="transparent")
        frame.columnconfigure(0, weight=1)

        self._filter_control = ctk.CTkSegmentedButton(
            frame, values=["ALL", "LX", "KP"], command=self._set_filter,
            height=theme.HEIGHT["control"],
            font=theme.ui_font(theme.SIZE["chip"], "bold"),
            selected_color=theme.ACCENT, selected_hover_color=theme.ACCENT,
            unselected_color=theme.SURFACE_CHIP,
            unselected_hover_color=theme.HOVER_SUBTLE)
        self._filter_control.set(self._bus_filter)
        self._filter_control.grid(row=0, column=0, sticky="w")
        attach_tooltip(self._filter_control,
                       "Filter cards by bus family. LX includes buses 500–900. "
                       "Cards are numbered in order; electrical wiring is unchanged.")
        accent_outline_button(frame, "+ Add Splitter", self._add_clicked,
                              width=150).grid(row=0, column=1, sticky="e")

        # Riser-derived wiring is trustworthy; the auto-derived convention is a
        # guess, so it gets the amber treatment until a human signs it off.
        source = self.session.design.topology_source
        review_label = "Wiring reviewed"
        review_tooltip = "Confirms the splitter wiring matches the riser diagram."
        if source == "riser":
            glyph, note = "ℹ", "Wiring below was read from the riser diagram."
            bg, border, fg = theme.SURFACE, theme.BORDER, theme.TEXT_TERTIARY
            check_accent = theme.ACCENT
        elif source == "manual":
            glyph, note = "ℹ", "Wiring is authored here. Mark it reviewed when complete."
            bg, border, fg = theme.SURFACE, theme.BORDER, theme.TEXT_TERTIARY
            check_accent = theme.ACCENT
            review_label = "Wiring complete and reviewed"
            review_tooltip = "Confirms the splitter wiring authored here is complete and reviewed."
        elif source == "auto-derived":
            glyph = "⚠"
            note = ("Riser extraction was incomplete — the wiring below is a "
                    "best-guess convention. Check it against the riser diagram.")
            bg, border, fg = (theme.BANNER_BG, theme.BANNER_BORDER,
                              theme.BANNER_TEXT)
            check_accent = theme.WARNING
        else:
            # Unknown/legacy provenance keeps the conservative import warning.
            glyph = "⚠"
            note = ("Riser extraction was incomplete — the wiring below is a "
                    "best-guess convention. Check it against the riser diagram.")
            bg, border, fg = (theme.BANNER_BG, theme.BANNER_BORDER,
                              theme.BANNER_TEXT)
            check_accent = theme.WARNING

        banner = Card(frame, fg_color=bg, border_color=border, corner_radius=9)
        banner.grid(row=1, column=0, columnspan=2, sticky="ew",
                    pady=(theme.PAD["sm"], 0))
        banner.columnconfigure(1, weight=1)
        ctk.CTkLabel(banner, text=glyph, text_color=fg,
                     font=theme.ui_font(theme.SIZE["body"], "bold")).grid(
            row=0, column=0, sticky="w", padx=(14, theme.PAD["sm"]), pady=10)
        ctk.CTkLabel(banner, text=note, text_color=fg, anchor="w",
                     justify="left", wraplength=620,
                     font=theme.ui_font(theme.SIZE["chip"])).grid(
            row=0, column=1, sticky="w", pady=10)

        self._reviewed_var = tk.BooleanVar(value=self.session.topology_confirmed)

        def toggled():
            self.session.topology_confirmed = self._reviewed_var.get()
            self.on_change()

        reviewed_cb = _styled_checkbox(banner, review_label,
                                       self._reviewed_var, toggled,
                                       accent=check_accent, text_color=fg)
        reviewed_cb.grid(row=0, column=2, sticky="e", padx=(theme.PAD["md"], 14),
                         pady=10)
        attach_tooltip(
            reviewed_cb,
            review_tooltip + " Until it's "
            "checked, generating a worksheet shows a warning. Adding or removing "
            "hardware re-opens this for review.")
        return frame

    def _add_clicked(self):
        return prompt_add_splitter(self.winfo_toplevel(), self.session,
                            self.on_structure_change)

    def _remove_clicked(self, splitter):
        if not messagebox.askyesno(
            "Remove splitter?",
            f"Remove {splitter.id}?\n\nOutputs on other splitters that point "
            "to it become Spare; keypads it fed will need a new source.",
        ):
            return
        self.on_hardware_change(
            lambda: remove_splitter(self.session.design, splitter.id))

    def _renumber_clicked(self, splitter, entry, lx_bus=None, reset_bus=None):
        if not entry.winfo_exists():
            return  # widget already torn down by a prior rebuild
        text = entry.get().strip()
        cur_num = splitter.id.rsplit("-", 1)[-1]
        if not text.isdigit():
            entry.delete(0, "end")
            entry.insert(0, cur_num)
            return False
        new_number = int(text)
        if str(new_number) == cur_num and (lx_bus is None or lx_bus == _lx_bus_number(splitter)):
            return True  # unchanged
        try:
            renumber_splitter(self.session.design, splitter.id, new_number, lx_bus=lx_bus)
        except HardwareError as exc:
            entry.delete(0, "end")
            entry.insert(0, cur_num)
            if reset_bus is not None:
                reset_bus()
            messagebox.showwarning("Can't renumber splitter", str(exc),
                                   parent=entry.winfo_toplevel())
            return False
        self.on_structure_change()
        return True

    # ---- splitter cards ----

    def _output_choices(self, splitter) -> list[str]:
        design = self.session.design
        ordered = self._ordered_splitters()
        if splitter.splitter_type == "KP":
            numbers = {int(keypad.number) for keypad in design.keypads}
            numbers.update(_wiring_device_numbers(
                design, re.compile(r"KEYPAD(?:\s*#|-)(\d+)", re.I)))
            targets = [f"KEYPAD #{number}" for number in sorted(numbers)]
            others = [f"To {other.id}" for other in ordered
                      if other.id != splitter.id and other.splitter_type == "KP"]
        else:
            numbers = {int(rsp.number) for rsp in design.rsps}
            numbers.update(_wiring_device_numbers(
                design, re.compile(r"RSP[- ](\d+)", re.I)))
            targets = [f"RSP-{number}" for number in sorted(numbers)]
            by_id = {item.id: item for item in design.splitters}
            bus_number = _lx_bus_number(splitter, by_id)
            others = [f"To {other.id}" for other in ordered
                      if other.id != splitter.id and other.splitter_type == "LX"
                      and _lx_bus_number(other, by_id) == bus_number]
        return ["Spare"] + targets + others

    def _input_choices(self, splitter) -> list[str]:
        design = self.session.design
        ordered = self._ordered_splitters()
        if splitter.splitter_type == "LX":
            by_id = {item.id: item for item in design.splitters}
            bus_number = _lx_bus_number(splitter, by_id)
            bus = [f"{bus_number} BUS IN FROM XR/550"]
            upstream = [f"From {other.id}" for other in ordered
                        if other.id != splitter.id and other.splitter_type == "LX"
                        and _lx_bus_number(other, by_id) == bus_number]
        else:
            bus = ["KEYPAD BUS IN FROM XR/550"]
            upstream = [f"From {other.id}" for other in ordered
                        if other.id != splitter.id and other.splitter_type == "KP"]
        return bus + upstream

    def _build_splitter_card(self, splitter, parent=None) -> ctk.CTkFrame:
        card = Card(self.body if parent is None else parent)
        card.columnconfigure(1, weight=1)

        id_row = ctk.CTkFrame(card, fg_color="transparent")
        id_row.grid(row=0, column=0, sticky="w", padx=(12, 0), pady=(11, 0))
        is_lx = splitter.splitter_type == "LX"
        prefix = "710-LX" if is_lx else splitter.id.rsplit("-", 1)[0] + "-"
        ctk.CTkLabel(id_row, text=prefix, text_color=theme.TEXT,
                     font=theme.mono_font(13, "bold")).pack(side="left")
        bus_entry = None
        if is_lx:
            bus_entry = _styled_entry(id_row, width=48,
                                     height=theme.HEIGHT["control"],
                                     justify="center", font=theme.mono_font(13, "bold"))
            bus_entry.insert(0, _lx_bus_number(splitter))
            bus_entry.pack(side="left")
            attach_tooltip(bus_entry, "LX bus: 500, 600, 700, 800, or 900")
            ctk.CTkLabel(id_row, text="-", text_color=theme.TEXT,
                         font=theme.mono_font(13, "bold")).pack(side="left")
        num_entry = _styled_entry(id_row, width=40,
                                  height=theme.HEIGHT["control"],
                                  justify="center", font=theme.mono_font(13, "bold"))
        num_entry.insert(0, splitter.id.rsplit("-", 1)[-1])
        num_entry.pack(side="left")

        committing_id = False

        def reset_bus():
            if bus_entry is not None and bus_entry.winfo_exists():
                bus_entry.delete(0, "end")
                bus_entry.insert(0, _lx_bus_number(splitter))

        def commit_id(_event=None):
            nonlocal committing_id
            if committing_id or not num_entry.winfo_exists():
                return
            committing_id = True
            try:
                bus = bus_entry.get().strip() if bus_entry is not None else None
                result = self._renumber_clicked(splitter, num_entry, lx_bus=bus, reset_bus=reset_bus)
                reset_bus()
                return result
            finally:
                committing_id = False

        for entry in (num_entry, bus_entry):
            if entry is not None and parent is None:
                entry.bind("<Return>", commit_id)
                entry.bind("<FocusOut>", commit_id)
        card.commit_pending = commit_id

        loc_var = tk.StringVar(value=splitter.location or "")

        def loc_edited(*_a):
            splitter.location = loc_var.get().strip() or None
            self.on_change()

        loc_var.trace_add("write", loc_edited)
        _styled_entry(card, textvariable=loc_var,
                      placeholder_text="Splitter location",
                      ).grid(row=0, column=1, sticky="ew",
                             padx=(theme.PAD["sm"], theme.PAD["xs"]),
                             pady=(11, 0))

        remove_button(card, lambda s=splitter: self._remove_clicked(s)).grid(
            row=0, column=2, padx=(0, theme.PAD["sm"]), pady=(11, 0))

        # -- IN: the current feed, styled as the chip the spec asks for while
        # staying an editable combobox (a tech retypes these by hand).
        in_row = ctk.CTkFrame(card, fg_color="transparent")
        in_row.grid(row=1, column=0, columnspan=3, sticky="ew",
                    padx=12, pady=(theme.PAD["sm"], 0))
        in_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(in_row, text="IN", width=30, anchor="w",
                     text_color=theme.TEXT_TERTIARY,
                     font=theme.ui_font(theme.SIZE["badge"], "bold")).grid(
            row=0, column=0, sticky="w")

        first_input = _first_input(splitter)
        in_var = tk.StringVar(value=first_input)
        combo = SearchableComboBox(
            in_row, variable=in_var, height=theme.HEIGHT["control"],
            corner_radius=theme.RADIUS["control"], border_width=1,
            values=self._input_choices(splitter),
            allow_custom=True,
            font=theme.mono_font(theme.SIZE["meta"]),
            dropdown_fg_color=theme.SURFACE, dropdown_text_color=theme.TEXT,
            dropdown_hover_color=theme.HOVER_SUBTLE,
            dropdown_font=theme.ui_font(theme.SIZE["chip"]),
        )
        combo.grid(row=0, column=1, sticky="ew")
        self._tone_input(combo, first_input)
        combo.configure(command=lambda value, s=splitter, c=combo:
                        self._commit_input(s, value, c))

        # -- OUT: one full-width row per port so destination suffixes stay
        # readable even when all three outputs link to long splitter IDs.
        out_row = ctk.CTkFrame(card, fg_color="transparent")
        out_row.grid(row=2, column=0, columnspan=3, sticky="ew",
                     padx=12, pady=(6, 11))
        out_row.columnconfigure(1, weight=1)

        choices = self._output_choices(splitter)
        outs = list(splitter.outputs or [])
        for i in range(3):
            ctk.CTkLabel(out_row, text=f"OUT {i + 1}", width=38, anchor="w",
                         text_color=theme.TEXT_TERTIARY,
                         font=theme.ui_font(theme.SIZE["badge"], "bold")).grid(
                row=i, column=0, sticky="w", pady=(0 if i == 0 else 4, 0))
            current = outs[i] if i < len(outs) else "Spare"
            values = list(choices) if current in choices else [current] + list(choices)
            holder, menu = _bordered_searchable_menu(
                out_row, values, None, tone=_menu_tone(current))
            menu.configure(
                command=lambda value, s=splitter, idx=i, h=holder, m=menu:
                self._commit_output(s, idx, value, h, m))
            menu.set(current)
            holder.grid(row=i, column=1, sticky="ew",
                        padx=(theme.PAD["xs"], 0), pady=(0 if i == 0 else 4, 0))
        return card

    def _tone_input(self, combo: ctk.CTkComboBox, value: str) -> None:
        """Bus feeds read neutral; a splitter-to-splitter feed reads accent."""
        link = (value or "").strip()[:5].lower() == "from "
        if link:
            combo.configure(fg_color=theme.ACCENT_TINT, border_color=theme.ACCENT,
                            text_color=theme.ACCENT, button_color=theme.ACCENT_TINT,
                            button_hover_color=theme.ACCENT_TINT)
        else:
            combo.configure(fg_color=theme.SURFACE_CHIP,
                            border_color=theme.BORDER_STRONG,
                            text_color=theme.TEXT_SECOND,
                            button_color=theme.SURFACE_CHIP,
                            button_hover_color=theme.HOVER_SUBTLE)

    def _commit_input(self, splitter, value: str, combo=None):
        self._set_input(splitter, value)
        if combo is not None and combo.winfo_exists():
            combo.set(_first_input(splitter))
            self._tone_input(combo, _first_input(splitter))

    def _commit_output(self, splitter, index, value, holder, menu):
        self._set_output(splitter, index, value)
        if menu.winfo_exists():
            actual = splitter.outputs[index] if index < len(splitter.outputs or []) else 'Spare'
            menu.set(actual)
            _style_menu(holder, menu, _menu_tone(actual))

    def _set_input(self, splitter, value: str):
        val = value.strip()
        design = self.session.design
        target = DevicePortRef(splitter.id, "IN")
        current = next((edge for edge in design.connections if edge.target == target), None)
        parent_text = val[5:].strip() if val[:5].casefold() == "from " else None
        known_parent = parent_text and any(
            item.id == parent_text for item in design.splitters)
        panel_feed = (
            val.casefold() == "keypad bus in from xr/550"
            if splitter.splitter_type.upper() == "KP"
            else bool(re.fullmatch(
                r"\d{3}\s+BUS\s+IN\s+FROM\s+XR/550", val, re.I)))
        if val and not known_parent and not panel_feed:
            before_graph = _graph_signature(design)
            before_inputs = dict(splitter.inputs or {})
            set_splitter_input(design, splitter.id, None)
            key = ("KP-Bus In" if splitter.splitter_type.upper() == "KP"
                   else "LX-Bus In")
            splitter.inputs = {key: val}
            if (_graph_signature(design) != before_graph
                    or splitter.inputs != before_inputs):
                self.session.topology_confirmed = False
                self.on_change()
                self._schedule_topology_rebuild()
            return
        source = None
        if val[:5].casefold() == "from ":
            parent = val[5:].strip()
            if current is not None and current.source.device_id == parent:
                source = current.source
            else:
                occupied = {edge.source for edge in design.connections
                            if current is None or edge.id != current.id}
                source = next((DevicePortRef(parent, f"OUT{index}")
                               for index in range(1, 4)
                               if DevicePortRef(parent, f"OUT{index}") not in occupied), None)
                if source is None:
                    messagebox.showwarning(
                        "Connection not allowed", f"{parent} has no free output ports")
                    self.refresh()
                    return
        elif val:
            source = (DevicePortRef("MSP", "PROG")
                      if splitter.splitter_type == "KP"
                      else DevicePortRef("MSP", f"LX{_bus_label(val).split()[0]}"))
        before = _graph_signature(design)
        before_inputs = dict(splitter.inputs or {})
        try:
            set_splitter_input(design, splitter.id, source)
        except TopologyError as exc:
            messagebox.showwarning("Connection not allowed", str(exc))
            self.refresh()
            return
        if (_graph_signature(design) != before
                or splitter.inputs != before_inputs):
            self.session.topology_confirmed = False
            self.on_change()
            self._schedule_topology_rebuild()

    def _set_output(self, splitter, index: int, value: str):
        design = self.session.design
        before = _graph_signature(design)
        before_outputs = list(splitter.outputs or [])
        try:
            set_splitter_output(design, splitter.id, index, value)
        except TopologyError as exc:
            messagebox.showwarning("Connection not allowed", str(exc))
            self.refresh()
            return
        if (_graph_signature(design) != before
                or splitter.outputs != before_outputs):
            self.session.topology_confirmed = False
            self.on_change()
            self._schedule_topology_rebuild()

    # ---- topology panel ----

    def _schedule_topology_rebuild(self) -> None:
        """Coalesce rebuilds: the IN combobox is a text field, so its trace
        fires per keystroke while a tech types "From 710-…"."""
        if self._topo_after is not None:
            with contextlib.suppress(Exception):
                self.after_cancel(self._topo_after)
        self._topo_after = self.after(150, self._rebuild_topology)

    def _rebuild_topology(self, *, force: bool = False) -> None:
        self._topo_after = None
        if not self._topo_body.winfo_exists():
            return
        topology = build_topology(self.session.design)
        # Nothing the tree *shows* changed — splitter locations, for one, live
        # only on the cards — so leave the panel (and its scroll position) be.
        if not force and topology == self._topology:
            return
        self._topology = topology
        for w in self._topo_body.winfo_children():
            w.destroy()
        self._render_topology(topology)

    def _render_topology(self, topology: Topology) -> None:
        row = 0
        root = ctk.CTkFrame(self._topo_body, fg_color="transparent")
        root.grid(row=row, column=0, sticky="w", pady=(2, 6))
        # The root is the one solid chip in the tree; Chip's variants are all
        # tinted, so it is composed here rather than shoehorned into one.
        root_chip = ctk.CTkFrame(root, fg_color=theme.NODE_ROOT_BG,
                                 corner_radius=theme.RADIUS["control"])
        root_chip.pack(side="left")
        ctk.CTkLabel(root_chip, text=topology.root_label,
                     text_color=theme.NODE_ROOT_TEXT,
                     font=theme.mono_font(theme.SIZE["chip"], "bold")).grid(
            row=0, column=0, padx=9, pady=4)
        if topology.root_meta:
            ctk.CTkLabel(root, text=topology.root_meta,
                         text_color=theme.TEXT_TERTIARY,
                         font=theme.ui_font(theme.SIZE["meta"])).pack(
                side="left", padx=(theme.PAD["sm"], 0))
        row += 1

        if not topology.groups:
            _empty_note(self._topo_body, "Nothing wired yet.").grid(
                row=row, column=0, sticky="w", pady=theme.PAD["md"])
            return

        for group in topology.groups:
            block = ctk.CTkFrame(self._topo_body, fg_color="transparent")
            block.grid(row=row, column=0, sticky="ew", pady=(0, 6))
            block.columnconfigure(1, weight=1)
            SectionLabel(block, group.label).grid(
                row=0, column=0, columnspan=2, sticky="w", padx=(2, 0),
                pady=(0, 3))
            self._render_children(block, group.nodes, start_row=1)
            row += 1

    def _render_children(self, parent, nodes: list[TopoNode], *,
                         start_row: int) -> None:
        """Draw the indent guide (a 2px rail) plus one subtree per node."""
        # height=1, not the CTkFrame default: a childless frame requests 200×200,
        # and with grid_propagate off that floor would push every nested row
        # 200px tall. sticky="ns" then stretches the rail to whatever height the
        # subtree beside it actually needs.
        rail = ctk.CTkFrame(parent, width=2, height=1, fg_color=theme.BORDER,
                            corner_radius=0)
        rail.grid(row=start_row, column=0, sticky="ns", padx=(6, 0))
        rail.grid_propagate(False)
        stack = ctk.CTkFrame(parent, fg_color="transparent")
        stack.grid(row=start_row, column=1, sticky="ew")
        stack.columnconfigure(0, weight=1)
        for i, node in enumerate(nodes):
            self._render_node(stack, node).grid(row=i, column=0, sticky="ew",
                                                pady=1)

    def _render_node(self, parent, node: TopoNode) -> ctk.CTkFrame:
        wrap = ctk.CTkFrame(parent, fg_color="transparent")
        wrap.columnconfigure(1, weight=1)

        line = ctk.CTkFrame(wrap, fg_color="transparent")
        line.grid(row=0, column=0, columnspan=2, sticky="w")
        # The 10×2 tick that ties this node back to its parent's rail.
        tick = ctk.CTkFrame(line, width=10, height=2, fg_color=theme.BORDER,
                            corner_radius=0)
        tick.pack(side="left", pady=(2, 0))
        tick.pack_propagate(False)
        self._node_chip(line, node).pack(side="left", padx=(4, 0))
        if node.meta:
            ctk.CTkLabel(line, text=node.meta, text_color=theme.TEXT_TERTIARY,
                         font=theme.ui_font(theme.SIZE["badge"])).pack(
                side="left", padx=(6, 0))

        if node.children:
            self._render_children(wrap, node.children, start_row=1)
        return wrap

    def _node_chip(self, parent, node: TopoNode) -> ctk.CTkFrame:
        click = self._node_command(node)
        if node.kind == "splitter":
            return Chip(parent, node.label, variant="accent_tint", pill=False,
                        mono=True, size=theme.SIZE["chip"], padx=8, pady=3,
                        border_width=2, corner_radius=theme.RADIUS["control"],
                        on_click=click)
        if node.kind == "spare":
            return Chip(parent, "Spare", variant="dashed", pill=False,
                        size=theme.SIZE["meta"], bold=False, padx=8, pady=2,
                        corner_radius=theme.RADIUS["chip"])
        if node.kind == "link":
            return Chip(parent, node.label, variant="accent_tint", pill=False,
                        mono=True, size=theme.SIZE["meta"], padx=8, pady=2,
                        bold=False, corner_radius=theme.RADIUS["chip"],
                        on_click=click)
        if node.kind == "missing":
            return Chip(parent, node.label, variant="warning", pill=False,
                        size=theme.SIZE["meta"], padx=8, pady=2,
                        corner_radius=theme.RADIUS["chip"])
        # rsp / keypad / other: a quiet outline chip.
        return Chip(parent, node.label, variant="outline", pill=False, mono=True,
                    size=theme.SIZE["meta"], bold=False, padx=8, pady=2,
                    corner_radius=theme.RADIUS["chip"], on_click=click)

    def _node_command(self, node: TopoNode) -> Callable[[], None] | None:
        if node.kind in ("splitter", "link") and node.ref:
            return lambda ref=node.ref: self._focus_card(ref)
        if self.on_navigate is None:
            return None
        if node.kind == "rsp":
            return lambda: self.on_navigate("RSP/POWER")
        if node.kind == "keypad":
            return lambda: self.on_navigate("KEYPADS")
        return None

    def _focus_card(self, splitter_id: str) -> None:
        """Scroll the clicked node's card into view and pulse it."""
        if splitter_id not in self._cards and any(
                s.id == splitter_id for s in self.session.design.splitters):
            self._set_filter("ALL")
        card = self._cards.get(splitter_id)
        if card is None or not card.winfo_exists():
            return
        # Reaches into CustomTkinter internals — the scrollable frame exposes
        # no public scroll-to-child API. Never let a layout race raise here.
        with contextlib.suppress(Exception):
            self.body.update_idletasks()
            content = max(self.body.winfo_reqheight(), 1)
            self.body._parent_canvas.yview_moveto(
                min(1.0, max(0.0, card.winfo_y() / content)))
        flash(card, theme.ACCENT_TINT)


# ------------------------------------------------------------------ #
# KEYPADS                                                               #
# ------------------------------------------------------------------ #

class KeypadsTab(ctk.CTkFrame):
    def __init__(self, master, session: Session, on_change,
                 on_structure_change=None, on_hardware_change=None, *,
                 on_navigate: Callable[[str], None] | None = None,
                 on_programming_change: Callable[[], None] | None = None,
                 on_renumber: Callable[[], None] | None = None):
        super().__init__(master, fg_color="transparent")
        self.session = session
        self.on_change = on_change
        self.on_programming_change = on_programming_change or on_change
        self.on_structure_change = on_structure_change or on_change
        self.on_renumber = on_renumber or self.on_structure_change
        # Removals route through here so the editor can report cascade fallout;
        # falls back to a plain mutate + structure-refresh when unset.
        self.on_hardware_change = on_hardware_change or (
            lambda mutate: (mutate(), self.on_structure_change()))
        # Accepted for a uniform tab contract; this tab has nothing to link to.
        self.on_navigate = on_navigate
        self._number_vars: dict[int, tk.StringVar] = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.body.grid(row=0, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        auto_hide_scrollbar(self.body)
        self.refresh()

    def refresh(self):
        pending_numbers = {number: variable.get() for number, variable in self._number_vars.items()}
        self._number_vars.clear()
        self._pending_numbers = pending_numbers
        reconcile_keypads(self.session.remotelink, self.session.design)
        for w in self.body.winfo_children():
            w.destroy()

        header = ctk.CTkFrame(self.body, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        header.columnconfigure(0, weight=1)
        SectionLabel(header, "Keypads").grid(row=0, column=0, sticky="w")
        accent_outline_button(header, "+ Add Keypad", self._add_clicked,
                              width=150).grid(row=0, column=1, sticky="e")

        keypads = self.session.design.keypads
        if not keypads:
            _empty_note(self.body, "No keypads in this design.").grid(
                row=1, column=0, pady=24)
            return
        for i, kp in enumerate(keypads):
            self._build_keypad_card(kp).grid(row=i + 1, column=0,
                                             sticky="ew", pady=4)

    def _add_clicked(self):
        return prompt_add_keypad(self.winfo_toplevel(), self.session,
                          self.on_structure_change)

    def _remove_clicked(self, kp):
        if not messagebox.askyesno(
            "Remove keypad?",
            f"Remove KEYPAD #{kp.number}?\n\nSplitter outputs feeding it "
            "become Spare.",
        ):
            return
        self.on_hardware_change(
            lambda: remove_keypad(self.session.design, kp.number))

    def commit_numbers(self):
        numbers = {}
        try:
            for number, variable in self._number_vars.items():
                value = variable.get().strip()
                if not value.isascii() or not value.isdigit():
                    raise HardwareError(f"Enter whole keypad numbers between 1 and {MAX_KEYPADS}.")
                numbers[number] = int(value)
            final = [numbers.get(kp.number, kp.number) for kp in self.session.design.keypads]
            if any(not 1 <= value <= MAX_KEYPADS for value in final):
                raise HardwareError(f"Keypad number must be between 1 and {MAX_KEYPADS}.")
            if len(set(final)) != len(final):
                raise HardwareError("Each keypad needs a unique number. Pick a free number.")
            changed = [(old, new) for old, new in numbers.items() if old != new]
            if any(new in {kp.number for kp in self.session.design.keypads} for _, new in changed):
                raise HardwareError("Pick a free keypad number, then make the next change.")
            for old, new in changed:
                renumber_session_keypad(self.session, old, new)
        except HardwareError as exc:
            messagebox.showwarning("Can't save keypad numbers", str(exc),
                                   parent=self.winfo_toplevel())
            return False
        if changed:
            self._number_vars.clear()
            self.on_renumber()
        return True

    def _build_keypad_card(self, kp, parent=None) -> ctk.CTkFrame:
        card = Card(self.body if parent is None else parent)
        card.columnconfigure(1, weight=1)

        id_row = ctk.CTkFrame(card, fg_color="transparent")
        id_row.grid(row=0, column=0, sticky="w", padx=12, pady=(11, 0))
        ctk.CTkLabel(id_row, text="KEYPAD #", text_color=theme.TEXT,
                     font=theme.mono_font(13, "bold")).pack(side="left")
        num_entry = _styled_entry(id_row, width=44, justify="center",
                                  font=theme.mono_font(13, "bold"))
        if parent is None:
            number_var = tk.StringVar(value=self._pending_numbers.get(kp.number, str(kp.number)))
            self._number_vars[kp.number] = number_var
            num_entry.configure(textvariable=number_var)
            number_var.trace_add("write", lambda *_: self.on_change())
        else:
            num_entry.insert(0, str(kp.number))
        num_entry.pack(side="left")
        attach_tooltip(num_entry, f"Keypad device number (1–{MAX_KEYPADS}). Wiring and programming follow it.")

        committing = False

        def commit_number(_event=None):
            nonlocal committing
            if committing or not num_entry.winfo_exists():
                return
            committing = True
            try:
                if parent is None:
                    return self.commit_numbers()
                value = num_entry.get().strip()
                if value == str(kp.number):
                    return True
                try:
                    if not value.isascii() or not value.isdigit():
                        raise HardwareError(f"Enter a whole keypad number between 1 and {MAX_KEYPADS}.")
                    renumber_session_keypad(self.session, kp.number, int(value))
                except HardwareError as exc:
                    num_entry.delete(0, "end")
                    num_entry.insert(0, str(kp.number))
                    messagebox.showwarning("Can't renumber keypad", str(exc),
                                           parent=num_entry.winfo_toplevel())
                    return False
                self.on_renumber()
                return True
            finally:
                committing = False

        num_entry.bind("<Return>", commit_number)
        num_entry.bind("<FocusOut>", commit_number)
        card.commit_pending = commit_number

        location = ctk.CTkTextbox(
            card, height=60, wrap="word", border_width=1,
            border_color=theme.BORDER_STRONG, fg_color=theme.SURFACE,
            text_color=theme.TEXT, font=theme.ui_font(theme.SIZE["chip"]),
            corner_radius=theme.RADIUS["button"])
        location.insert("1.0", kp.location or "")
        location.grid(row=0, column=1, sticky="ew",
                      padx=(theme.PAD["sm"], theme.PAD["xs"]), pady=(11, 0))
        location.edit_modified(False)

        def loc_edited(_event=None, k=kp):
            if not location.edit_modified():
                return
            location.edit_modified(False)
            k.location = location.get("1.0", "end-1c").strip() or None
            self.on_change()

        location.bind("<<Modified>>", loc_edited)

        remove_button(card, lambda k=kp: self._remove_clicked(k)).grid(
            row=0, column=2, padx=(0, theme.PAD["sm"]), pady=(11, 0))

        # Source is editable — a removed splitter blanks it and the
        # keypad.source_missing rule sends the tech back here.
        src_row = ctk.CTkFrame(card, fg_color="transparent")
        src_row.grid(row=1, column=0, columnspan=2, sticky="w",
                     padx=12, pady=(6, 11))
        ctk.CTkLabel(src_row, text="SOURCE", text_color=theme.TEXT_TERTIARY,
                     font=theme.ui_font(theme.SIZE["badge"], "bold"),
                     ).pack(side="left")
        choices = _keypad_source_choices(self.session)
        current = (kp.source or "").strip()
        values = choices if not current or current in choices \
            else [current] + choices
        holder, menu = _bordered_menu(
            src_row, values, None,
            tone=_menu_tone(current), width=200)
        def commit_source(value, menu=menu, holder=holder):
            self._set_source(kp, value)
            if menu.winfo_exists():
                menu.set(kp.source or '— select source —')
                _style_menu(holder, menu, _menu_tone(kp.source or ''))
        menu.configure(command=commit_source)
        menu.set(current or "— select source —")
        holder.pack(side="left", padx=(theme.PAD["sm"], 0))

        rl = effective_keypad(self.session.remotelink, kp)
        rl_row = ctk.CTkFrame(card, fg_color=theme.SURFACE_SUBTLE,
                              corner_radius=theme.RADIUS["control"])
        rl_row.grid(row=2, column=0, columnspan=3, sticky="ew",
                    padx=12, pady=(0, 11))
        for column in range(4):
            rl_row.columnconfigure(column, weight=1)

        ctk.CTkLabel(
            rl_row, text="REMOTELINK", text_color=theme.TEXT_TERTIARY,
            font=theme.ui_font(theme.SIZE["badge"], "bold"),
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=10,
               pady=(8, 3))

        def label(parent, text, column):
            ctk.CTkLabel(
                parent, text=text, anchor="w", text_color=theme.TEXT_TERTIARY,
                font=theme.ui_font(theme.SIZE["label"]),
            ).grid(row=1, column=column, sticky="w", padx=(10, 4))

        label(rl_row, "Display name", 0)
        label(rl_row, "Device type", 1)
        label(rl_row, "Communication", 2)
        label(rl_row, "Displayed areas", 3)

        name_var = tk.StringVar(value=rl.name)
        name_var.trace_add(
            "write", lambda *_a, k=kp, v=name_var:
            self._set_rl_field(k, "name", v.get()))
        _styled_entry(rl_row, textvariable=name_var).grid(
            row=2, column=0, sticky="ew", padx=(10, 4), pady=(0, 9))

        device_labels = {
            "Door": "door",
            "Fire": "fire",
            "Keypad": "keypad",
            "Zone expander": "zone_expander",
            "V-Plex / PL500": "vplex_pl500",
        }
        key_to_label = {value: text for text, value in device_labels.items()}
        holder, menu = _bordered_menu(
            rl_row, list(device_labels),
            lambda value, k=kp: self._set_rl_field(
                k, "device_type", device_labels[value]),
            tone="connected", width=145,
        )
        menu.set(key_to_label.get(rl.device_type, "Keypad"))
        holder.grid(row=2, column=1, sticky="ew", padx=4, pady=(0, 9))

        # Calibration proved only keypad-bus communication for every device
        # type. Show that fact, but don't pretend there are editable choices.
        comm = Chip(
            rl_row, "Keypad bus", variant="neutral", pill=False,
            size=theme.SIZE["chip"], padx=8, pady=4,
        )
        comm.grid(row=2, column=2, sticky="w", padx=4, pady=(0, 9))
        attach_tooltip(
            comm,
            "Every calibrated RemoteLink device used keypad-bus communication. "
            "Unverified raw choices are intentionally unavailable.",
        )

        areas_var = tk.StringVar(value=rl.disp_areas)
        def commit_device_type(value):
            self._set_rl_field(kp, 'device_type', device_labels[value])
            areas_var.set(effective_keypad(self.session.remotelink, kp).disp_areas)
        menu.configure(command=commit_device_type)
        areas_var.trace_add(
            "write", lambda *_a, k=kp, v=areas_var:
            self._set_rl_field(k, "disp_areas", v.get()))
        _styled_entry(rl_row, textvariable=areas_var).grid(
            row=2, column=3, sticky="ew", padx=(4, 10), pady=(0, 9))
        return card

    def _set_rl_field(self, kp, field: str, value: str):
        number = int(kp.number)
        configured = self.session.remotelink.keypads.get(number)
        if configured is None:
            configured = effective_keypad(self.session.remotelink, kp)
            self.session.remotelink.keypads[number] = configured
        if field == "device_type" and value not in KEYPAD_DEVICE_TYPES:
            return
        setattr(configured, field, value.strip())
        if field == "device_type":
            configured.disp_areas = KEYPAD_DEFAULT_DISPLAY_AREAS[value]
            # The default displayed-area shape changes with device type.
            # Rebuild after the menu callback returns so its entry reflects it.
            self.after_idle(self.refresh)
        self.on_programming_change()

    def _set_source(self, kp, value: str):
        design = self.session.design
        before = _graph_signature(design)
        try:
            set_keypad_source(design, kp.number, value)
        except TopologyError as exc:
            messagebox.showwarning("Connection not allowed", str(exc))
            self.refresh()
            return
        if _graph_signature(design) != before:
            self.session.topology_confirmed = False
            self.on_change()


# ------------------------------------------------------------------ #
# POWER (RSP / power-supply pairs)                                      #
# ------------------------------------------------------------------ #

class PowerTab(ctk.CTkFrame):
    """RSP / power-supply locations and expander add/remove. An RSP and its
    power supply share a room, so one entry writes both (same contract as
    apply_location_conflict)."""

    def __init__(self, master, session: Session, on_change,
                 on_structure_change=None, on_hardware_change=None, *,
                 on_renumber=None,
                 on_navigate: Callable[[str], None] | None = None):
        super().__init__(master, fg_color="transparent")
        self.session = session
        self.on_change = on_change
        self.on_structure_change = on_structure_change or on_change
        # Renaming a pair keeps its zone addresses and wiring, so it must not
        # trigger the structure path that repacks LX bus ranges.
        self.on_renumber = on_renumber or self.on_structure_change
        # Removals route through here so the editor can report cascade fallout;
        # falls back to a plain mutate + structure-refresh when unset.
        self.on_hardware_change = on_hardware_change or (
            lambda mutate: (mutate(), self.on_structure_change()))
        # Accepted for a uniform tab contract; this tab has nothing to link to.
        self.on_navigate = on_navigate
        self._location_vars: dict[int, tk.StringVar] = {}
        self._number_vars: dict[int, tk.StringVar] = {}
        self._syncing_locations = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.body.grid(row=0, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        auto_hide_scrollbar(self.body)
        self.refresh()

    def refresh(self):
        self._location_vars.clear()
        pending_numbers = {number: variable.get() for number, variable in self._number_vars.items()}
        self._number_vars.clear()
        self._pending_numbers = pending_numbers
        for w in self.body.winfo_children():
            w.destroy()

        design = self.session.design
        ps_by_number = {ps.number: ps for ps in design.power_supplies}

        header = ctk.CTkFrame(self.body, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text="One location per RSP — the expander, its power supply, and "
                 "the 66 block live in the same room. Edits propagate to "
                 "every sheet.",
            font=theme.ui_font(theme.SIZE["meta"]),
            text_color=theme.TEXT_TERTIARY,
            wraplength=440, justify="left", anchor="w",
        ).grid(row=0, column=0, sticky="w")
        accent_outline_button(header, "+ Add Expander", self._add_clicked,
                              width=150).grid(row=0, column=1, sticky="e",
                                              padx=(theme.PAD["sm"], 0))

        if not design.rsps:
            _empty_note(self.body, "No RSPs in this design.").grid(
                row=1, column=0, pady=24)
            return

        for i, rsp in enumerate(design.rsps):
            self._build_rsp_card(rsp, ps_by_number).grid(
                row=i + 1, column=0, sticky="ew", pady=4)

    def commit_numbers(self):
        numbers = {}
        try:
            for number, variable in self._number_vars.items():
                value = variable.get().strip()
                if not value.isascii() or not value.isdigit():
                    raise HardwareError("Enter whole RSP/PS numbers between 1 and 15.")
                numbers[number] = int(value)
            changed = any(old != new for old, new in numbers.items())
            renumber_expanders(self.session.design, numbers)
        except HardwareError as exc:
            messagebox.showwarning("Can't save RSP/PS numbers", str(exc), parent=self.winfo_toplevel())
            return False
        if changed:
            self._number_vars.clear()
            self.on_renumber()
        return True

    def sync_locations(self):
        """Reflect external assignments without rebuilding fields or firing edits."""
        self._syncing_locations = True
        try:
            for rsp in self.session.design.rsps:
                variable = self._location_vars.get(rsp.number)
                value = rsp.location or ""
                # Keep a trailing space while the user is typing a room name.
                if variable is not None and variable.get().strip() != value.strip():
                    variable.set(value)
        finally:
            self._syncing_locations = False

    def _add_clicked(self):
        return prompt_add_expander(self.winfo_toplevel(), self.session,
                            self.on_structure_change)

    def _remove_clicked(self, rsp):
        zr = f"Z{min(rsp.zones)}–Z{max(rsp.zones)}" if rsp.zones else "no zones"
        if not messagebox.askyesno(
            "Remove expander?",
            f"Remove RSP-{rsp.number} / PS-{rsp.number} ({rsp.model})?\n\n"
            f"This deletes its entire zone block ({zr}) including any "
            "descriptions you've entered. Splitter outputs feeding it become "
            "Spare. Module numbering keeps the gap (zone addresses are "
            "physical).",
        ):
            return
        self.on_hardware_change(
            lambda: remove_expander(self.session.design, rsp.number))

    def _build_rsp_card(self, rsp, ps_by_number, parent=None) -> ctk.CTkFrame:
        card = Card(self.body if parent is None else parent)
        card.columnconfigure(1, weight=1)

        zr = f"Z{min(rsp.zones)}–Z{max(rsp.zones)}" if rsp.zones else "no zones"
        id_row = ctk.CTkFrame(card, fg_color="transparent")
        id_row.grid(row=0, column=0, sticky="w", padx=12, pady=(11, 0))
        ctk.CTkLabel(id_row, text="RSP / PS", text_color=theme.TEXT,
                     font=theme.mono_font(13, "bold")).pack(side="left", padx=(0, 6))
        num_entry = _styled_entry(id_row, width=45, justify="center",
                                  font=theme.mono_font(13, "bold"))
        if parent is None:
            number_var = tk.StringVar(value=self._pending_numbers.get(rsp.number, str(rsp.number)))
            self._number_vars[rsp.number] = number_var
            num_entry.configure(textvariable=number_var)
            number_var.trace_add("write", lambda *_: self.on_change())
        else:
            num_entry.insert(0, str(rsp.number))
        num_entry.pack(side="left")
        attach_tooltip(num_entry, "Shared RSP and power supply number (1–15). Zone addresses stay the same.")
        committing = False

        def commit_number(_event=None):
            nonlocal committing
            if committing or not num_entry.winfo_exists():
                return
            committing = True
            try:
                value = num_entry.get().strip()
                if value == str(rsp.number):
                    return True
                try:
                    if not value.isascii() or not value.isdigit():
                        raise HardwareError("Enter a whole RSP/PS number between 1 and 15.")
                    renumber_expander(self.session.design, rsp.number, int(value))
                except HardwareError as exc:
                    num_entry.delete(0, "end")
                    num_entry.insert(0, str(rsp.number))
                    messagebox.showwarning("Can't renumber RSP/PS", str(exc),
                                           parent=num_entry.winfo_toplevel())
                    return False
                self.on_renumber()
                return True
            finally:
                committing = False

        card.commit_pending = self.commit_numbers if parent is None else commit_number
        meta = ctk.CTkFrame(card, fg_color="transparent")
        meta.grid(row=1, column=0, sticky="w", padx=12, pady=(4, 11))
        Chip(meta, rsp.model, variant="outline", pill=False,
             size=theme.SIZE["meta"], bold=False, padx=7, pady=2).pack(side="left")
        Chip(meta, zr, variant="neutral", pill=False, mono=True,
             size=theme.SIZE["meta"], bold=False, padx=7, pady=2).pack(
            side="left", padx=(theme.PAD["xs"], 0))

        loc_var = tk.StringVar(value=rsp.location or "")
        if parent is None:
            self._location_vars[rsp.number] = loc_var

        def loc_edited(*_a, r=rsp):
            if self._syncing_locations:
                return
            value = loc_var.get().strip() or None
            r.location = value
            ps = next((ps for ps in self.session.design.power_supplies
                       if ps.number == r.number), None)
            if ps is not None:
                ps.location = value
            self.on_change()

        loc_var.trace_add("write", loc_edited)
        _styled_entry(card, textvariable=loc_var,
                      placeholder_text="RSP location",
                      ).grid(row=0, column=1, rowspan=2, sticky="ew",
                             padx=(theme.PAD["sm"], theme.PAD["xs"]),
                             pady=(11, 11))

        remove_button(card, lambda r=rsp: self._remove_clicked(r)).grid(
            row=0, column=2, rowspan=2, padx=(0, theme.PAD["sm"]))
        return card
