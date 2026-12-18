import sys
import os
import json
import copy
import queue
import threading
import subprocess
import contextlib
import shutil
import tempfile
import webbrowser
from datetime import date, datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
from tkinterdnd2 import TkinterDnD, DND_FILES

sys.path.insert(0, str(Path(__file__).parent))

from paths import APP_NAME, resource_path, output_dir, next_rev_path, latest_rev_path
from generate_dmp_ws import (
    build_dmp_design_from_pdf,
    write_dmp_xlsx,
    ensure_searchable_pdf,
    resolve_original_pdf,
    DEFAULT_TEMPLATE,
)
from parse_dmp_worksheet import parse_dmp_worksheet, worksheet_looks_like_dmp
from parse_bom import parse_bom, NotBOMError
from bom_review_dialog import ask_bom_review
from inject_door_chart import inject, _slugify
from session import (
    SESSION_EXT,
    Session,
    SessionLoadError,
    clear_recovery,
    create_blank_session,
    default_session_path,
    ensure_editable_zones,
    list_recent_sessions,
    load_recovery,
    load_session,
    normalize_rsp_tokens,
    normalize_zone_descriptions,
    pending_recovery,
    record_worksheet,
    save_session,
    sessions_dir,
    set_aside_recovery,
    sync_master_zones,
    unique_session_path,
    worksheet_fingerprint,
)
from timefmt import short_datetime
from editor_frame import EditorFrame, _site_defaults
from new_project_dialog import ask_new_project
from topology_service import ensure_explicit_topology, project_legacy_topology
from validation import remotelink_readiness_issues, worksheet_readiness_issues
from riser_render import generate_riser_bundle
from riser_scene import layout_riser, sync_riser_document, validate_riser
from editor_tabs import auto_hide_scrollbar
from tk_compat import install_scrollbar_redraw_fix, install_touchpad_scroll
from rl_injector.account_doc import render_text
from rl_injector.errors import InjectorError
from rl_injector.rl_config import resolve_config
from rl_injector.xml_export import (
    generate_configured_account_xml,
    inspect_account,
    preview_account_summary,
)
import theme
from ui_widgets import (
    Card,
    Chip,
    IconTile,
    ModeToggle,
    SectionLabel,
    bind_click,
    ghost_button,
    primary_button,
    remove_button,
    secondary_button,
)
import updater

DOOR_CHART_TEMPLATE = resource_path("door_chart_template_blank.xlsx")
PREFS_PATH = Path.home() / ".c1_door_chart_app.json"
SPINNER_FRAMES = list("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")

_WORKFLOW_HELP = """The editor is the working document. The Excel files are artifacts \
generated from it — they are never re-imported, so always re-open the .dmps project to \
make changes.

1. CREATE NEW PROJECT OR IMPORT/OPEN
   Create New Project on home or File (Cmd/Ctrl+N) needs only a site / school name. \
Local code, two-line address, MSP location, sheet number, prepared by, and issue date \
are optional. Create saves a collision-safe .dmps in Sessions and opens RISER with \
the existing MSP/title block and no invented equipment or wiring. Cancel saves nothing.
   Or drop/browse a PDF, DMP worksheet or BOM (.xlsx), or saved project (.dmps), or use File \
→ Open (Cmd/Ctrl+O). PDF/XLSX imports and reopened projects start on ZONES, using the \
same editor. Recent projects reopen without requesting the original source file.

2. EDIT  (seven tabs)
   • SITE — school, address, contact, tech, install date, IP / gateway, XR-550 location, \
and RemoteLink panel connection settings. Setup seeds the riser title; later SITE \
edits and drawing-title edits stay independent, including after save/reopen. RISER \
→ Copy from SITE explicitly copies school, local code, address, and school name as \
the project title (confirming a different nonempty title). Other drawing fields stay \
unchanged; drawing edits never overwrite SITE.
   • ZONES — searchable grid of every zone. Filter chips: All / Needs attention (blank or \
"NEW" description) / Spares / Errors. Double-click a cell to edit, including its \
RemoteLink zone type.
   • SPLITTERS — splitter wiring and CAD conflicts. Tick "Wiring reviewed" once you've \
checked the wiring (required before FINAL). For a manual design, review your authored \
connections; its topology is not a failed PDF extraction.
   • KEYPADS — location, source, RemoteLink device type, name, and displayed areas. \
Keypad 1 sourced directly from MSP is the normal service-keypad convention, not a \
separate equipment type.
   • RSP/POWER — RSP / power-supply locations; add or remove expanders here.
   • REMOTELINK — account, users, arming model, optional advanced settings, and a live \
read-back receipt of the account that will be generated.
   • RISER — auto-layout the shared topology, adjust devices and orthogonal cable routes, \
add markup, edit the title block, and review riser-specific warnings. Add Device opens \
the shared hardware forms; double-click a device to edit it globally. Select and drag \
wire callout text independently. Delete on text hides the label, not its wire; select \
the wire for Restore Label or Reset Label Position. Label edits support Undo/Redo.

   Naming rules the checks enforce: SPARE must be uppercase, and RSP references \
must be hyphenated (RSP-3, not RSP 3).

3. SAVE
   Saving is explicit — click Save (or Ctrl/Cmd+S). The orange dot and "Unsaved changes" \
mean you have edits that aren't on disk yet. A background recovery file guards against \
crashes between saves.
   File → Save As… switches to a new .dmps file and keeps the old file; only projects \
saved in the configured Sessions folder appear in Open Recent. Recovery follows the \
new path; cancel or save failure keeps the old path. Changing the output folder changes \
the active Sessions/recent folder. A SITE name edit changes future output filenames \
and revision series, not the current project filename; use Save As to rename it.

4. GENERATE  (repeat as needed)
   The footer generates the worksheet, door chart, riser, or encrypted RemoteLink account. \
Risers need no source file or worksheet, even for an MSP-only design. Worksheets use \
the shared design and warn about missing site fields, RSPs/zones, and wiring review. \
The chart is built from a worksheet: manual projects must generate their own worksheet \
in this runtime first, including after reopen; unrelated same-name files are not used. \
Imported XLSX files can be charted immediately; existing imported-project fallback stays unchanged.
   Each worksheet/chart/riser run writes the next revision \
— school_dmp_rev1.xlsx, rev2, … — keeping earlier revisions, so the normal loop is: \
generate, print, review with the superintendent, edit, regenerate. If checks are failing \
you'll see a summary first; worksheet/riser warnings do not block generation. You stay in the editor the \
whole time; a notification offers to open the finished file.

   RemoteLink generation uses the settings reviewed across SITE, ZONES, KEYPADS, and \
REMOTELINK. Readiness guidance precedes the passphrase dialog: a numeric account/local \
code and installed RSP zones are required. Missing prerequisites block only RemoteLink \
export, never project creation/editing. Master-template rows without installed RSP \
ownership are excluded. Its final dialog is read-only and asks only for the encryption passphrase. \
Review the receipt before importing; after import, a qualified technician must verify the \
account before sending programming to a panel. Help → Inspect RemoteLink Account opens \
an existing encrypted export without changing it.

Hardware changes (manual or imported): add or remove expanders, splitters, and keypads. \
LX splitters support LX500–LX900 with independent per-bus numbering and matching-bus \
connections. RSP module numbers and zone addresses are independent; existing devices \
are not renumbered after removal. \
Removing hardware re-points anything that fed it to "Spare" and unsources affected \
keypads — the app pops a summary and routes you to review the new wiring. Template \
capacities: 15 expanders, 20 LX + 12 KP splitters, 28 keypads."""

ctk.set_default_color_theme("blue")


class CTkDnD(ctk.CTk, TkinterDnD.DnDWrapper):
    """customtkinter root with tkinterdnd2's bundled tkdnd loaded.

    tkinterdnd2 ships the tkdnd binaries cross-platform, so drag-and-drop works
    in the packaged build without relying on a system-installed Tcl extension.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.TkdndVersion = TkinterDnD._require(self)


def open_file(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform == "win32":
        os.startfile(str(path))
    else:
        subprocess.Popen(["xdg-open", str(path)])


def reveal_in_folder(path: Path) -> None:
    """Show `path` selected in the OS file browser.

    Linux has no cross-desktop "reveal", so it settles for opening the parent.
    """
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    elif sys.platform == "win32":
        subprocess.Popen(["explorer", f"/select,{path}"])
    else:
        subprocess.Popen(["xdg-open", str(Path(path).parent)])


def load_prefs() -> dict:
    try:
        return json.loads(PREFS_PATH.read_text())
    except Exception:
        return {}


def save_prefs(data: dict) -> None:
    try:
        PREFS_PATH.write_text(json.dumps(data))
    except Exception:
        pass


def _app_version() -> str:
    """Read the app version from the bundled VERSION file (empty if missing)."""
    try:
        return resource_path("VERSION").read_text().strip()
    except Exception:
        return ""


class TextRedirector:
    def __init__(self, widget, root):
        self._widget = widget
        self._root = root

    def write(self, s):
        def _insert():
            self._widget.configure(state="normal")
            self._widget.insert("end", s)
            self._widget.see("end")
            self._widget.configure(state="disabled")
        self._root.after(0, _insert)

    def flush(self):
        pass


class App:
    def __init__(self):
        install_scrollbar_redraw_fix()
        # Resolve the appearance mode before the first widget exists —
        # CustomTkinter samples the active mode when a widget is constructed,
        # so a later switch would leave the root window in the wrong palette.
        theme.set_mode(load_prefs().get("appearance_mode", "light"))
        self.root = CTkDnD()
        install_touchpad_scroll(self.root)
        _version = _app_version()
        self.root.title(APP_NAME + (f"  v{_version}" if _version else ""))
        self.root.geometry("1000x680")
        self.root.minsize(860, 560)
        self.root.resizable(True, True)

        # Windows title-bar icon (distinct from the .exe's embedded icon by design).
        if sys.platform == "win32":
            with contextlib.suppress(Exception):
                self.root.iconbitmap(str(resource_path("logos/icons/toolbar-icon.ico")))

        self.state = "idle"
        self.pdf_path: Path | None = None
        self.dmp_path: Path | None = None
        self.door_chart_path: Path | None = None
        self.parsed_design = None
        self.session: Session | None = None
        self.editor: EditorFrame | None = None

        # Which artifact is generating right now: "worksheet" | "chart" | None.
        # Generation runs in the background while the editor stays up.
        self._generating: str | None = None
        self._creating_project = False

        self._spinner_jobs: list[str] = []
        self._recent_scan = None
        self._recent_poll_job = None
        self._recent_frame = None

        # Output folder — configurable per machine via the meta section picker.
        self.output_dir: Path = output_dir()

        self._build_layout()
        self._show_drop_zone()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Route EVERY quit path through _on_close/_shutdown. The red close button
        # fires WM_DELETE_WINDOW, but the macOS Apple-menu Quit and Cmd-Q hit Tk's
        # default handler, which tears down Tcl (Tcl_Exit -> C exit()) while the
        # Python interpreter is finalizing — that runs PyMuPDF's global-context
        # destructor, which flushes buffered MuPDF warnings back into a dead
        # interpreter and segfaults. Intercepting the Apple-menu Quit makes those
        # paths use our hard-exit shutdown instead.
        if sys.platform == "darwin":
            try:
                self.root.createcommand("::tk::mac::Quit", self._on_close)
            except Exception:
                pass

        # Tk swallows exceptions raised inside widget callbacks, which reads
        # as "the button does nothing". Surface them instead.
        self.root.report_callback_exception = self._on_ui_exception

        # Manual-save shortcut (active only while the editor is open).
        shortcut = "<Command-s>" if sys.platform == "darwin" else "<Control-s>"
        self.root.bind_all(shortcut, self._save_shortcut)

        # Menu-bar shortcuts (mirror File + Worksheet). Handlers self-guard.
        mod = "Command" if sys.platform == "darwin" else "Control"
        self.root.bind_all(f"<{mod}-n>", lambda _e=None: self._create_new_project())
        self.root.bind_all(f"<{mod}-o>", lambda _e=None: self._choose_pdf())
        self.root.bind_all(f"<{mod}-w>", lambda _e=None: self._process_another())
        self.root.bind_all(f"<{mod}-e>", lambda _e=None: self._generate_worksheet())
        self.root.bind_all(f"<{mod}-d>", lambda _e=None: self._generate_door_chart())
        self.root.bind_all(f"<{mod}-r>", lambda _e=None: self._generate_riser())
        self.root.bind_all("<F11>", self._toggle_fullscreen)
        if sys.platform == "darwin":
            self.root.bind_all("<Control-Command-f>", self._toggle_fullscreen)
        self.root.bind("<Escape>", self._exit_fullscreen, add="+")
        self.root.bind("<Configure>", self._window_view_changed, add="+")

        try:
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind("<<Drop>>", self._on_drop)
            # Enter/leave only light up the drop zone. They must hand tkdnd the
            # incoming action back verbatim, or the drop itself is refused.
            self.root.dnd_bind("<<DropEnter>>", self._on_drag_over)
            self.root.dnd_bind("<<DropLeave>>", self._on_drag_out)
        except Exception as e:
            print(f"Drag-and-drop unavailable: {e}", file=sys.stderr)

        # Background update check shortly after the window is up (silent: only
        # surfaces a dialog when a newer release exists and wasn't skipped).
        self._update_dialog: ctk.CTkToplevel | None = None
        self.root.after(1200, lambda: self._check_for_updates(silent=True))

    # ------------------------------------------------------------------ #
    # Layout shell                                                          #
    # ------------------------------------------------------------------ #

    def _build_layout(self):
        """Application chrome: toolbar / main / collapsible terminal / status bar.

        The main area swaps between two surfaces: a centered scrollable "flow"
        column (home, parsing, generation progress, review/done screens) and
        the full-bleed project editor.
        """
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)

        self._build_menubar()
        self._build_toolbar()

        # The header's 1px bottom border.
        ctk.CTkFrame(self.root, height=1, corner_radius=0,
                     fg_color=theme.BORDER).grid(row=1, column=0, sticky="ew")

        # Main area
        self.main = ctk.CTkFrame(self.root, fg_color="transparent")
        self.main.grid(row=2, column=0, sticky="nsew")
        self.main.columnconfigure(0, weight=1)
        self.main.rowconfigure(0, weight=1)

        # Centered flow column (home / progress / review screens), inside a
        # scroll host. The home stack — drop zone, recents, output-folder row —
        # is now taller than the minimum window, and the output-folder picker
        # is the only way to change where files land, so it must never be
        # stranded below the fold. auto_hide_scrollbar keeps the trough out of
        # sight until it's actually needed.
        self._flow_host = ctk.CTkScrollableFrame(self.main, fg_color="transparent")
        self._flow_host.grid(row=0, column=0, sticky="nsew")
        self._flow_host.columnconfigure(0, weight=1)
        auto_hide_scrollbar(self._flow_host)

        self.flow = ctk.CTkFrame(self._flow_host, fg_color="transparent")
        self.flow.grid(row=0, column=0)
        self.flow.columnconfigure(0, weight=1, minsize=600)

        self.input_section = ctk.CTkFrame(self.flow, fg_color="transparent")
        self.input_section.grid(row=0, column=0, sticky="ew", pady=(36, 0))
        self.input_section.columnconfigure(0, weight=1)

        self.action_section = ctk.CTkFrame(self.flow, fg_color="transparent")
        self.action_section.columnconfigure(0, weight=1)

        # Full-bleed editor host (gridded when a project is open)
        self.editor_section = ctk.CTkFrame(self.main, fg_color="transparent")
        self.editor_section.columnconfigure(0, weight=1)
        self.editor_section.rowconfigure(0, weight=1)

        # Collapsible terminal panel
        self.term_section = ctk.CTkFrame(self.root, fg_color="transparent")
        self.term_section.columnconfigure(0, weight=1)
        self._term_visible = False
        self._build_terminal()

        ctk.CTkFrame(self.root, height=1, corner_radius=0,
                     fg_color=theme.BORDER).grid(row=4, column=0, sticky="ew")
        self._build_statusbar()

    def _build_menubar(self):
        """Native menu bar (File + Worksheet) — the app's primary controls.

        Every command reuses an existing handler that already runs its own
        guards, so switching/closing mid-edit still prompts to save and the
        worksheet actions stay no-ops when no project is open.
        """
        is_mac = sys.platform == "darwin"
        accel = (lambda key: f"Cmd+{key}") if is_mac else (lambda key: f"Ctrl+{key}")

        self._menubar = tk.Menu(self.root)

        # ---- Application menu (macOS) ----
        # On macOS "Check for Updates…" belongs in the bold app-name menu — the
        # native home users expect (matching Sparkle apps). Commands added to a
        # menu named "apple" appear at the top of that application menu.
        if is_mac:
            app_menu = tk.Menu(self._menubar, name="apple")
            self._menubar.add_cascade(menu=app_menu)
            app_menu.add_command(
                label="Check for Updates…",
                command=lambda: self._check_for_updates(silent=False))

        # ---- File ----
        file_menu = tk.Menu(self._menubar, tearoff=0,
                            postcommand=self._refresh_file_menu)
        self._file_menu = file_menu
        self._recent_menu = tk.Menu(file_menu, tearoff=0)

        file_menu.add_command(label="Create New Project", accelerator=accel("N"),
                              command=self._create_new_project)
        file_menu.add_command(label="Open…", accelerator=accel("O"),
                              command=self._choose_pdf)
        file_menu.add_cascade(label="Open Recent", menu=self._recent_menu)
        file_menu.add_separator()
        file_menu.add_command(label="Close Project", accelerator=accel("W"),
                              command=self._process_another)
        file_menu.add_command(label="Save", accelerator=accel("S"),
                              command=self._save_shortcut)
        file_menu.add_command(label="Save As…", command=self._save_as)
        file_menu.add_command(label="Revert to Saved…",
                              command=self._revert_clicked)
        file_menu.add_separator()
        file_menu.add_command(label="Quit", accelerator=accel("Q"),
                              command=self._on_close)
        self._menubar.add_cascade(label="File", menu=file_menu)

        # ---- Worksheet ----
        ws_menu = tk.Menu(self._menubar, tearoff=0,
                          postcommand=self._refresh_worksheet_menu)
        self._worksheet_menu = ws_menu
        ws_menu.add_command(label="Generate Worksheet", accelerator=accel("E"),
                            command=self._generate_worksheet)
        ws_menu.add_command(label="Generate Door Chart", accelerator=accel("D"),
                            command=self._generate_door_chart)
        ws_menu.add_command(label="Generate Riser", accelerator=accel("R"),
                            command=self._generate_riser)
        self._menubar.add_cascade(label="Worksheet", menu=ws_menu)

        # Native window state is shared by the menu and the riser toolbar.
        self._view_menu = tk.Menu(self._menubar, tearoff=0,
                                  postcommand=self._sync_fullscreen_controls)
        self._view_menu.add_command(
            label="Full screen", command=self._toggle_fullscreen,
            accelerator="Ctrl+Cmd+F" if is_mac else "F11")
        self._menubar.add_cascade(label="View", menu=self._view_menu)

        # ---- Help (always present — lowers the README-dependence) ----
        help_menu = tk.Menu(self._menubar, tearoff=0)
        help_menu.add_command(label="Field-Edit Workflow…",
                              command=self._show_workflow_help)
        help_menu.add_command(label="Keyboard Shortcuts…",
                              command=self._show_shortcuts_help)
        help_menu.add_command(label="Open README", command=self._open_readme)
        help_menu.add_separator()
        help_menu.add_command(label="Inspect RemoteLink Account…",
                              command=self._show_inspect_remotelink_dialog)
        # On macOS "Check for Updates…" already lives in the app menu above.
        if not is_mac:
            help_menu.add_separator()
            help_menu.add_command(
                label="Check for Updates…",
                command=lambda: self._check_for_updates(silent=False))
        self._menubar.add_cascade(label="Help", menu=help_menu)

        self.root.configure(menu=self._menubar)

    def _is_fullscreen(self):
        return self.root.tk.getboolean(self.root.attributes("-fullscreen"))

    def _sync_fullscreen_controls(self):
        fullscreen = self._is_fullscreen()
        self._view_menu.entryconfigure(
            0, label="Exit full screen" if fullscreen else "Full screen")
        if self.editor is not None:
            self.editor.riser_tab.set_fullscreen(fullscreen)

    def _toggle_fullscreen(self, _event=None):
        self.root.attributes("-fullscreen", not self._is_fullscreen())
        self._sync_fullscreen_controls()
        return "break"

    def _exit_fullscreen(self, _event=None):
        if self._is_fullscreen():
            self.root.attributes("-fullscreen", False)
            self._sync_fullscreen_controls()
            return "break"
        return None

    def _window_view_changed(self, event):
        # Toplevel bindings also see child resizes. Only native window changes
        # need to refresh state, including the macOS green full-screen button.
        if event.widget is self.root:
            self._sync_fullscreen_controls()

    def _refresh_file_menu(self):
        """Rebuild dynamic File-menu state each time it opens."""
        editing = self.state == "editing" and self.editor is not None
        state = "normal" if editing else "disabled"
        self._file_menu.entryconfigure("Save", state=state)
        self._file_menu.entryconfigure("Save As…", state=state)
        self._file_menu.entryconfigure("Close Project", state=state)
        can_revert = editing and self.session is not None and self.session.path
        self._file_menu.entryconfigure(
            "Revert to Saved…", state="normal" if can_revert else "disabled")

        self._recent_menu.delete(0, "end")
        # Native accessibility also invokes menu postcommands. A filesystem
        # scan here can freeze the entire app on an unavailable cloud folder.
        recents = getattr(self, '_recent_menu_cache', [])
        if not recents:
            self._recent_menu.add_command(label="(No recent projects)",
                                          state="disabled")
            return
        for summary in recents:
            self._recent_menu.add_command(
                label=summary.school_name or "(untitled)",
                command=lambda p=summary.path: self._open_session_path(p),
            )

    def _refresh_worksheet_menu(self):
        """Enable the worksheet actions only while a project is open and idle."""
        idle = (self.state == "editing" and self.editor is not None
                and self._generating is None)
        self._worksheet_menu.entryconfigure(
            "Generate Worksheet", state="normal" if idle else "disabled")
        # Resolve the source only when the action is invoked; its handler
        # already explains a missing worksheet. Never enumerate files here.
        can_chart = idle
        self._worksheet_menu.entryconfigure(
            "Generate Door Chart", state="normal" if can_chart else "disabled")
        self._worksheet_menu.entryconfigure(
            "Generate Riser", state="normal" if idle else "disabled")

    def _build_toolbar(self):
        bar = ctk.CTkFrame(self.root, fg_color=theme.CHROME,
                           corner_radius=0, height=theme.HEIGHT["header"])
        bar.grid(row=0, column=0, sticky="ew")
        bar.grid_propagate(False)
        bar.columnconfigure(3, weight=1)  # spacer: pushes the right-hand controls out

        # Icon-only mark; the wordmark is too wide for a 52px bar.
        logo_path = resource_path("logos/c1_icon_logo_transparent.png")
        try:
            from PIL import Image as _PILImage
            pil_img = _PILImage.open(logo_path)
            self._toolbar_logo = ctk.CTkImage(light_image=pil_img, size=(22, 22))
            ctk.CTkLabel(bar, image=self._toolbar_logo, text="").grid(
                row=0, column=0, padx=(theme.PAD["lg"], 10))
        except Exception:
            ctk.CTkLabel(bar, text="C1",
                         font=theme.ui_font(theme.SIZE["title"], "bold"),
                         text_color=theme.ACCENT).grid(
                row=0, column=0, padx=(theme.PAD["lg"], 10))

        title_cell = ctk.CTkFrame(bar, fg_color="transparent")
        title_cell.grid(row=0, column=1, sticky="w")
        self._title_lbl = ctk.CTkLabel(
            title_cell, text="No project open",
            font=theme.ui_font(theme.SIZE["title"], "bold"),
            text_color=theme.TEXT_TERTIARY, anchor="w",
        )
        self._title_lbl.pack(anchor="w")
        # The source filename identifies the project, so it belongs under the
        # project name rather than off in the status bar.
        self._source_lbl = ctk.CTkLabel(
            title_cell, text="", font=theme.ui_font(theme.SIZE["meta"]),
            text_color=theme.TEXT_TERTIARY, anchor="w",
        )

        # Save state reads as a pill beside the title; hidden with no project.
        self._save_pill = Chip(bar, "", variant="success",
                               size=theme.SIZE["label"])

        self._mode_toggle = ModeToggle(bar, on_change=self._on_mode_change)
        self._mode_toggle.grid(row=0, column=4, padx=(0, theme.PAD["sm"]))

        # File/worksheet actions now live in the native menu bar. The only
        # toolbar control is a quick "close project" affordance at the far
        # right; the weight-1 spacer column (col 3) pushes it there.
        self._close_btn = ghost_button(
            bar, "✕  Close project", self._process_another,
            height=theme.HEIGHT["button_md"], width=120,
            border_width=1, border_color=theme.BORDER_STRONG,
        )
        self._close_btn.grid(row=0, column=5, padx=(0, theme.PAD["md"]))
        self._set_toolbar_enabled(False)

    def _build_statusbar(self):
        bar = ctk.CTkFrame(self.root, fg_color=theme.CHROME,
                           corner_radius=0, height=theme.HEIGHT["statusbar"])
        bar.grid(row=5, column=0, sticky="ew")
        bar.grid_propagate(False)
        bar.columnconfigure(1, weight=1)

        self._status_lbl = ctk.CTkLabel(bar, text="Ready",
                                        font=theme.ui_font(theme.SIZE["meta"]),
                                        text_color=theme.TEXT_TERTIARY, anchor="w")
        self._status_lbl.grid(row=0, column=0, sticky="w",
                              padx=(theme.PAD["lg"], theme.PAD["md"]))

        # Deliberately NOT a second copy of the save state or the validation
        # chips — the header pill and the editor footer own those. This bar
        # answers the question neither of them does: where do generated files
        # land?
        self._outdir_lbl = ctk.CTkLabel(bar, text="",
                                        font=theme.ui_font(theme.SIZE["meta"]),
                                        text_color=theme.TEXT_TERTIARY, anchor="e")
        self._outdir_lbl.grid(row=0, column=2, sticky="e", padx=(0, theme.PAD["md"]))

        self._term_btn = ghost_button(
            bar, "▷ terminal", self._toggle_terminal,
            width=84, height=20, text_color=theme.ACCENT,
            font=theme.ui_font(theme.SIZE["meta"]),
        )
        self._term_btn.grid(row=0, column=3, sticky="e", padx=(0, theme.PAD["sm"]))

    def _build_terminal(self):
        self.term_text = ctk.CTkTextbox(
            self.term_section,
            height=200,
            font=ctk.CTkFont(family=theme.MONO_FAMILY, size=theme.SIZE["meta"]),
            fg_color=theme.SURFACE_SUBTLE,
            text_color=theme.TEXT_SECOND,
            border_width=1,
            border_color=theme.BORDER,
            corner_radius=theme.RADIUS["card"],
            state="disabled",
            wrap="word",
        )
        self.term_text.grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 6))
        self._redirector = TextRedirector(self.term_text, self.root)

    def _toggle_terminal(self):
        self._term_visible = not self._term_visible
        if self._term_visible:
            self.term_section.grid(row=3, column=0, sticky="ew")
            self._term_btn.configure(text="▽ terminal")
        else:
            self.term_section.grid_remove()
            self._term_btn.configure(text="▷ terminal")

    # ------------------------------------------------------------------ #
    # Chrome state                                                          #
    # ------------------------------------------------------------------ #

    def _set_toolbar_enabled(self, editing: bool):
        # Actions live in the menu bar (enabled live via the menus' postcommands);
        # the toolbar's only control is the close button, shown while a project
        # is open and hidden on the home screen.
        if editing:
            self._close_btn.grid()
        else:
            self._close_btn.grid_remove()

    def _on_mode_change(self, mode: str):
        """Persist the header toggle's choice. app.py owns the prefs file."""
        save_prefs({**load_prefs(), "appearance_mode": mode})

    def _set_project_title(self, text: str | None, dirty: bool = False,
                           status: str = "", backup_failed: bool = False):
        """Paint the header's project block. `status` is the editor's save
        string ("Saved 2:41 PM ✓"), which the saved pill shows verbatim. A
        failed crash-protection backup shows the editor's warning instead of
        the ordinary unsaved label."""
        if text:
            self._title_lbl.configure(text=text.upper(), text_color=theme.TEXT)
            if self._source_lbl.winfo_manager() != "pack":
                self._source_lbl.pack(anchor="w")
            if dirty and backup_failed:
                variant, label = "error", status
            elif dirty:
                variant, label = "warning", "● Unsaved changes"
            else:
                variant, label = "success", status or "Saved ✓"
            self._save_pill.set_variant(variant)
            self._save_pill.set_text(label)
            self._save_pill.grid(row=0, column=2, padx=(theme.PAD["md"], 0))
        else:
            self._title_lbl.configure(text="No project open",
                                      text_color=theme.TEXT_TERTIARY)
            self._source_lbl.pack_forget()
            self._save_pill.grid_remove()

    def _on_editor_status(self, text: str, dirty: bool):
        """EditorFrame save-state callback → the header save pill.

        The status bar deliberately stays out of this: the pill and the editor
        footer's Save button already say it, and a third voice saying the same
        thing reads as noise, not reassurance."""
        school = ""
        if self.session:
            school = self.session.design.site_info.school_name or "Untitled project"
        backup_failed = bool(getattr(self.editor, "backup_failed", False))
        self._set_project_title(school, dirty, status=text, backup_failed=backup_failed)
        # The first save creates session.path, which enables Revert.
        self._set_toolbar_enabled(self.state == "editing")

    def _revert_clicked(self):
        """Discard in-memory changes and reload the session from disk."""
        if self.state != "editing" or not self.session or not self.session.path:
            return
        school = self.session.design.site_info.school_name or "this project"
        when = (self.session.saved_at or "")[:16].replace("T", " ")
        if not messagebox.askyesno(
            "Revert to last save?",
            f"Discard all changes to {school} since the last save"
            + (f" ({when})" if when else "") + "?\n\nThis cannot be undone.",
        ):
            return
        path = self.session.path
        try:
            clear_recovery(path)
            fresh = load_session(path)
        except SessionLoadError as exc:
            messagebox.showerror("Couldn't revert", str(exc))
            return
        self._enter_editor(fresh)

    def _on_editor_validation(self, text: str, ok: bool):
        """Validation is surfaced by the tab-bar badges and the footer's issue
        chips, both owned by EditorFrame. The shell has nothing to add."""

    def _show_flow(self):
        """Show the centered flow column (and hide the editor surface)."""
        self.editor_section.grid_remove()
        self._flow_host.grid(row=0, column=0, sticky="nsew")

    # ------------------------------------------------------------------ #
    # Section 1 — Input                                                     #
    # ------------------------------------------------------------------ #

    def _clear_input_section(self):
        self._cancel_recent_poll()
        for w in self.input_section.winfo_children():
            w.destroy()
        self._show_flow()

    def _show_drop_zone(self):
        self._clear_input_section()
        self._show_flow()
        self._set_project_title(None)
        self._status_lbl.configure(text="Ready", text_color=theme.TEXT_TERTIARY)
        self._source_lbl.configure(text="")
        self._outdir_lbl.configure(text="")

        # Tk frames can't draw a dashed border, so the spec's dashed outline
        # degrades to a solid 2px one in the same colour.
        dz = ctk.CTkFrame(
            self.input_section,
            border_width=2,
            border_color=theme.BORDER_STRONG,
            corner_radius=12,
            fg_color=theme.SURFACE,
        )
        dz.grid(row=0, column=0, sticky="ew")
        dz.columnconfigure(0, weight=1)
        # Let the zone shrink-wrap its contents and impose the target size as a
        # row floor instead. Pinning the frame's own height clipped the
        # file-type chips off the bottom edge the moment the stack grew.
        self.input_section.rowconfigure(0, minsize=168)
        self._drop_zone = dz

        create_button = primary_button(dz, "Create New Project", self._create_new_project,
                                       width=200)
        create_button.grid(row=0, column=0, padx=24, pady=(28, 0))

        divider = ctk.CTkFrame(dz, fg_color="transparent")
        divider.grid(row=1, column=0, sticky="ew", padx=34, pady=(24, 0))
        divider.columnconfigure(0, weight=1)
        divider.columnconfigure(2, weight=1)
        for column in (0, 2):
            ctk.CTkFrame(divider, height=1, corner_radius=0,
                         fg_color=theme.BORDER_STRONG).grid(row=0, column=column, sticky="ew")
        ctk.CTkLabel(divider, text="or", font=theme.ui_font(theme.SIZE["chip"]),
                     text_color=theme.TEXT_SECOND).grid(row=0, column=1, padx=15)

        IconTile(dz, "⬆", size=44).grid(row=2, column=0, pady=(18, 10))
        ctk.CTkLabel(
            dz, text="Drop a design file to start",
            font=theme.ui_font(theme.SIZE["drop_title"], "bold"),
            text_color=theme.TEXT,
        ).grid(row=3, column=0)

        sub = ctk.CTkFrame(dz, fg_color="transparent")
        sub.grid(row=4, column=0, pady=(3, 0))
        ctk.CTkLabel(sub, text="or ", font=theme.ui_font(theme.SIZE["chip"]),
                     text_color=theme.TEXT_SECOND).pack(side="left")
        ctk.CTkLabel(sub, text="browse…",
                     font=theme.ui_font(theme.SIZE["chip"], "bold"),
                     text_color=theme.ACCENT).pack(side="left")

        types = ctk.CTkFrame(dz, fg_color="transparent")
        types.grid(row=5, column=0, pady=(12, 26))
        for kind in ("PDF", "XLSX", "BOM", "DMPS"):
            Chip(types, kind, size=theme.SIZE["label"]).pack(side="left", padx=3)

        def walk(widget):
            # Keep the creation button's native command/canvas bindings intact.
            # Only the import surface should open the file picker on click.
            if widget is create_button:
                return
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)

        for widget in walk(dz):
            widget.bind("<Button-1>", lambda _e: self._choose_pdf())
            widget.bind("<Enter>", lambda _e: self._set_drop_active(True))
            widget.bind("<Leave>", lambda _e: self._set_drop_active(False))

        self._show_recent_projects()
        self._show_output_dir_row()

    def _set_drop_active(self, active: bool):
        """Accent the drop zone — shared by pointer hover and drag-over."""
        dz = getattr(self, "_drop_zone", None)
        if dz is None or not dz.winfo_exists():
            return
        dz.configure(border_color=theme.ACCENT if active else theme.BORDER_STRONG)

    def _on_drag_over(self, event):
        self._set_drop_active(True)
        # tkdnd reads the handler's return value as the accepted action;
        # anything else refuses the drop.
        return getattr(event, "action", "copy")

    def _on_drag_out(self, event):
        self._set_drop_active(False)
        return getattr(event, "action", "copy")

    def _show_output_dir_row(self):
        # Output-folder picker lives on the home screen now that the old
        # job-details form (its previous host) is gone.
        row = ctk.CTkFrame(self.input_section, fg_color="transparent")
        row.grid(row=3, column=0, sticky="ew", pady=(theme.PAD["md"], 0))
        row.columnconfigure(1, weight=1)
        ctk.CTkLabel(row, text="Save output to:",
                     font=theme.ui_font(theme.SIZE["meta"]),
                     text_color=theme.TEXT_TERTIARY).grid(row=0, column=0, sticky="w")
        self._output_dir_label = ctk.CTkLabel(
            row, text=str(self.output_dir), font=theme.ui_font(theme.SIZE["meta"]),
            text_color=theme.ACCENT, anchor="w",
        )
        self._output_dir_label.grid(row=0, column=1, sticky="w", padx=(6, 0))
        change = ctk.CTkLabel(
            row, text="Change", text_color=theme.ACCENT,
            font=ctk.CTkFont(size=theme.SIZE["meta"], weight="bold", underline=True),
        )
        change.grid(row=0, column=2, padx=(theme.PAD["sm"], 0))
        bind_click(change, self._choose_output_dir)

    def _show_recent_projects(self):
        self._cancel_recent_poll()
        frame = ctk.CTkFrame(self.input_section, fg_color="transparent")
        frame.grid(row=2, column=0, sticky="ew", pady=(theme.PAD["lg"], 0))
        frame.columnconfigure(0, weight=1)
        self._recent_frame = frame
        ctk.CTkLabel(frame, text="Loading recent projects…",
                     text_color=theme.TEXT_TERTIARY).grid(row=0, column=0, sticky="w")

        # Filesystem enumeration can block indefinitely on a cloud/network
        # folder or an OS permission prompt. Never run it on Tk's thread.
        # Reuse a pending scan when returning home instead of leaking workers.
        if self._recent_scan is None or not self._recent_scan[0].is_alive():
            results = queue.SimpleQueue()
            scanner = list_recent_sessions
            def scan():
                try:
                    results.put((scanner(limit=4), False))
                except Exception:
                    results.put(([], True))
            worker = threading.Thread(target=scan, daemon=True, name="recent-projects")
            self._recent_scan = (worker, results)
            worker.start()
        self._poll_recent_projects(frame, self._recent_scan[1])

    def _cancel_recent_poll(self):
        if self._recent_poll_job is not None:
            self.root.after_cancel(self._recent_poll_job)
            self._recent_poll_job = None
        self._recent_frame = None

    def _poll_recent_projects(self, frame, results):
        self._recent_poll_job = None
        if frame is not self._recent_frame or not frame.winfo_exists():
            return
        try:
            recents, failed = results.get_nowait()
        except queue.Empty:
            self._recent_poll_job = self.root.after(
                100, lambda: self._poll_recent_projects(frame, results))
            return
        for child in frame.winfo_children():
            child.destroy()
        if failed:
            ctk.CTkLabel(frame, text="Recent projects unavailable. Browse to open a project.",
                         text_color=theme.TEXT_TERTIARY).grid(row=0, column=0, sticky="w")
            return
        self._recent_menu_cache = list(recents)
        if not recents:
            frame.destroy()
            return
        self._render_recent_projects(frame, recents)

    def _render_recent_projects(self, frame, recents):

        SectionLabel(frame, "Recent projects").grid(
            row=0, column=0, sticky="w", pady=(0, 6))

        for i, summary in enumerate(recents):
            card = Card(frame, hoverable=True)
            card.grid(row=i + 1, column=0, sticky="ew", pady=3)
            card.columnconfigure(1, weight=1)

            initial = (summary.school_name or "?").strip()[:1].upper() or "?"
            IconTile(card, initial, size=34,
                     font_size=theme.SIZE["title"]).grid(
                row=0, column=0, rowspan=2, padx=(theme.PAD["md"], 10),
                pady=theme.PAD["sm"])

            ctk.CTkLabel(
                card, text=summary.school_name,
                font=theme.ui_font(theme.SIZE["body"], "bold"),
                text_color=theme.TEXT, anchor="w",
            ).grid(row=0, column=1, sticky="w", pady=(theme.PAD["sm"], 0))
            ctk.CTkLabel(
                card, text=self._recent_meta(summary),
                font=theme.ui_font(theme.SIZE["meta"]),
                text_color=theme.TEXT_TERTIARY, anchor="w",
            ).grid(row=1, column=1, sticky="w", pady=(0, theme.PAD["sm"]))

            primary_button(
                card, "Open", lambda p=summary.path: self._open_session_path(p),
                height=theme.HEIGHT["button_sm"], width=64,
            ).grid(row=0, column=2, rowspan=2, padx=(theme.PAD["sm"], 6))
            remove_button(
                card,
                lambda p=summary.path, n=summary.school_name:
                    self._delete_session(p, n),
            ).grid(row=0, column=3, rowspan=2, padx=(0, theme.PAD["sm"]))

    @staticmethod
    def _recent_meta(summary) -> str:
        """"Saved Jul 1, 1:38 PM · from northview.pdf" — the ISO timestamp read
        as machine output, so it's rendered the way a person would say it."""
        saved = summary.saved_at or ""
        with contextlib.suppress(ValueError, TypeError):
            saved = short_datetime(datetime.fromisoformat(summary.saved_at))
        parts = [f"Saved {saved}"] if saved else []
        if summary.source_name:
            parts.append(f"from {summary.source_name}")
        return "  ·  ".join(parts)

    def _delete_session(self, path: Path, name: str):
        if not messagebox.askyesno(
            "Delete project?",
            f"Delete the saved project for {name}?\n\n"
            "Generated worksheets and door charts are not affected.",
        ):
            return
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        clear_recovery(path)
        if self.state == "idle":
            self._show_drop_zone()

    def _show_file_card(self, filename: str, *, parsing: bool, school_name: str = "",
                        busy_text: str = " Parsing PDF…"):
        self._clear_input_section()

        card = Card(self.input_section, border_color=theme.ACCENT,
                    fg_color=theme.ACCENT_TINT)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(1, weight=1)

        IconTile(card, "📄", size=40, tint=theme.SURFACE,
                 font_size=20).grid(row=0, column=0, rowspan=2,
                                    padx=(theme.PAD["md"], 10),
                                    pady=theme.PAD["md"])

        name_text = filename if len(filename) <= 52 else filename[:49] + "…"
        ctk.CTkLabel(
            card,
            text=name_text,
            font=theme.ui_font(theme.SIZE["control"], "bold"),
            text_color=theme.TEXT,
            anchor="w",
        ).grid(row=0, column=1, sticky="w", pady=(theme.PAD["md"], 2))

        if parsing:
            det_frame = ctk.CTkFrame(card, fg_color="transparent")
            det_frame.grid(row=1, column=1, sticky="w", pady=(0, theme.PAD["md"]))
            self._det_spinner_lbl = ctk.CTkLabel(
                det_frame, text="⠋", text_color=theme.TEXT_SECOND,
                font=theme.ui_font(theme.SIZE["control"]), width=18,
            )
            self._det_spinner_lbl.pack(side="left")
            ctk.CTkLabel(
                det_frame, text=busy_text, text_color=theme.TEXT_SECOND,
                font=theme.ui_font(theme.SIZE["control"]),
            ).pack(side="left")
            self._start_label_spinner(self._det_spinner_lbl)
        else:
            ctk.CTkLabel(
                card,
                text=f"Detected: {school_name}",
                text_color=theme.ACCENT,
                font=theme.ui_font(theme.SIZE["control"], "bold"),
                anchor="w",
            ).grid(row=1, column=1, sticky="w", pady=(0, theme.PAD["md"]))

        secondary_button(
            card, "Replace", self._replace_pdf,
            height=theme.HEIGHT["button_sm"], width=80,
        ).grid(row=0, column=2, rowspan=2, padx=theme.PAD["md"],
               pady=theme.PAD["md"])

    def _show_parse_error(self, exc: Exception, title: str = "Couldn't parse PDF"):
        self._clear_input_section()
        self._make_error_card(self.input_section, title, exc, self._show_drop_zone)

    # ------------------------------------------------------------------ #
    # Section 2 — Metadata form                                            #
    # ------------------------------------------------------------------ #

    def _choose_output_dir(self):
        chosen = filedialog.askdirectory(
            title="Choose output folder", initialdir=str(self.output_dir)
        )
        if not chosen:
            return
        self.output_dir = Path(chosen)
        save_prefs({**load_prefs(), "output_dir": str(self.output_dir)})
        with contextlib.suppress(Exception):
            self._output_dir_label.configure(text=str(self.output_dir))
        self._show_output_dir_status()

    def _show_output_dir_status(self):
        """Mirror the output folder in the status bar while a project is open —
        the home screen's picker is out of sight once you're editing, and it's
        the first thing you look for after a generate."""
        text = f"Output → {self.output_dir}" if self.state == "editing" else ""
        with contextlib.suppress(Exception):
            self._outdir_lbl.configure(text=text)

    # ------------------------------------------------------------------ #
    # Error card                                                            #
    # ------------------------------------------------------------------ #

    def _make_error_card(self, parent, title: str, exc: Exception, retry):
        card = Card(parent, fg_color=theme.ERROR_TINT,
                    border_color=theme.ERROR_BORDER)
        card.grid(row=0, column=0, sticky="ew", pady=theme.PAD["xs"])
        card.columnconfigure(1, weight=1)

        ctk.CTkLabel(card, text="⚠", text_color=theme.ERROR,
                     font=theme.ui_font(20, "bold")).grid(
            row=0, column=0, padx=(theme.PAD["lg"], theme.PAD["sm"]),
            pady=(theme.PAD["lg"], theme.PAD["xs"]), sticky="n")

        info = ctk.CTkFrame(card, fg_color="transparent")
        info.grid(row=0, column=1, sticky="ew", pady=theme.PAD["md"],
                  padx=(0, theme.PAD["lg"]))
        ctk.CTkLabel(info, text=title,
                     font=theme.ui_font(theme.SIZE["body"], "bold"),
                     text_color=theme.ERROR, anchor="w").pack(anchor="w")
        ctk.CTkLabel(info, text=str(exc)[:200],
                     font=theme.ui_font(theme.SIZE["meta"]),
                     text_color=theme.TEXT_SECOND, anchor="w",
                     wraplength=380).pack(anchor="w", pady=(2, theme.PAD["sm"]))
        primary_button(info, "Try again", retry, width=90,
                       height=theme.HEIGHT["button_md"]).pack(anchor="w")

    # ------------------------------------------------------------------ #
    # Toast                                                                 #
    # ------------------------------------------------------------------ #

    def _open_with_toast(self, path: Path | None):
        if not path:
            return
        open_file(path)
        self._show_toast(f"Opening {path.name} in Excel…")

    def _show_toast(self, message: str, action: tuple | None = None, *,
                    meta: str | None = None, folder: Path | None = None):
        """Slide-in completion card, bottom-right of the window.

        `action` is an optional ("Label", callback) button — used by generation
        completions ("rev 3 ready — Open"); a toast with an action lingers
        longer so it can actually be clicked. `meta` is the second line and
        `folder` adds a "Folder" button that reveals that path.

        It's a raw tk.Toplevel, so every colour goes through theme.resolve()
        and is re-applied on a mode switch. Tk gives raw frames no corner
        radius, so the card and the ✓ tile are square-cornered.
        """
        cursor = "pointinghand" if sys.platform == "darwin" else "hand2"

        toast = tk.Toplevel(self.root)
        toast.overrideredirect(True)
        # Tie it to the main window: without this, anything that raises the
        # root (clicking back into the app after a generate) buries the toast
        # behind it, and the "Open" button it exists to offer is unreachable.
        toast.transient(self.root)
        # The toplevel's own background, showing through a 1px inset, IS the
        # card border — a raw tk.Frame has no border_color of its own.
        card = tk.Frame(toast)
        card.pack(fill="both", expand=True, padx=1, pady=1)
        strip = tk.Frame(card, width=3)
        strip.pack(side="left", fill="y")
        body = tk.Frame(card)
        body.pack(side="left", fill="both", expand=True, padx=(11, 14),
                  pady=theme.PAD["md"])

        tile = tk.Frame(body, width=30, height=30)
        tile.pack(side="left", padx=(0, 10))
        tile.pack_propagate(False)
        tile_lbl = tk.Label(tile, text="✓", font=theme.ui_font(15, "bold"))
        tile_lbl.pack(expand=True)

        text_col = tk.Frame(body)
        text_col.pack(side="left", fill="both", expand=True)
        title_lbl = tk.Label(text_col, text=message, anchor="w",
                             font=theme.ui_font(theme.SIZE["body"], "bold"))
        title_lbl.pack(anchor="w")
        meta_lbl = None
        if meta:
            meta_lbl = tk.Label(text_col, text=meta, anchor="w",
                                font=theme.ui_font(theme.SIZE["meta"]))
            meta_lbl.pack(anchor="w", pady=(1, 0))

        def close():
            if toast.winfo_exists():
                toast.destroy()

        # tk.Button ignores bg on macOS's aqua theme, so the two actions are
        # click-bound labels — the only way to hold the accent fill on every OS.
        buttons: list[tuple[tk.Label, bool, tk.Frame]] = []

        def add_button(label: str, callback, primary: bool):
            # The border is a 1px frame showing through an inset, the same
            # trick the card itself uses. highlightthickness on an aqua Label
            # paints a ring straight through the text.
            edge = tk.Frame(body)
            edge.pack(side="left", padx=(theme.PAD["sm"], 0))
            btn = tk.Label(edge, text=label, cursor=cursor, padx=12, pady=6,
                           highlightthickness=0, borderwidth=0,
                           font=theme.ui_font(theme.SIZE["chip"], "bold"))
            btn.pack(padx=1, pady=1)
            for w in (edge, btn):
                w.bind("<Button-1>", lambda _e: (callback(), close()))
            buttons.append((btn, primary, edge))

        if action:
            add_button(action[0], action[1], True)
        if folder is not None:
            add_button("Folder", lambda: reveal_in_folder(folder), False)

        def style(_mode=None):
            if not toast.winfo_exists():
                return
            surface = theme.resolve(theme.SURFACE)
            toast.configure(bg=theme.resolve(theme.BORDER))
            strip.configure(bg=theme.resolve(theme.SUCCESS))
            for frame in (card, body, text_col, tile):
                frame.configure(bg=surface)
            tile.configure(bg=theme.resolve(theme.SUCCESS_TINT))
            tile_lbl.configure(bg=theme.resolve(theme.SUCCESS_TINT),
                               fg=theme.resolve(theme.SUCCESS))
            title_lbl.configure(bg=surface, fg=theme.resolve(theme.TEXT))
            if meta_lbl is not None:
                meta_lbl.configure(bg=surface,
                                   fg=theme.resolve(theme.TEXT_TERTIARY))
            for btn, primary, edge in buttons:
                if primary:
                    btn.configure(bg=theme.resolve(theme.ACCENT),
                                  fg=theme.resolve(theme.ON_ACCENT))
                    edge.configure(bg=theme.resolve(theme.ACCENT))
                else:
                    btn.configure(bg=surface, fg=theme.resolve(theme.TEXT))
                    edge.configure(bg=theme.resolve(theme.BORDER_STRONG))

        style()
        theme.bind_mode_change(toast, style)

        # A full update(), not merely update_idletasks(): the labels carry
        # CTkFonts, and until Tk has actually realised those fonts the toplevel
        # under-reports its requested width — which clipped the trailing action
        # button off the card, the one thing a toast with actions must not do.
        self.root.update_idletasks()
        toast.update()
        tw = toast.winfo_reqwidth()
        th = toast.winfo_reqheight()
        toast.geometry(f"{tw}x{th}")
        rx, ry = self.root.winfo_x(), self.root.winfo_y()
        rw, rh = self.root.winfo_width(), self.root.winfo_height()
        tx = rx + rw - tw - 20
        # Float clear of the footer: the generate buttons live there, and a
        # notification that covers the controls it is reporting on is worse
        # than one that sits above them.
        ty_end = ry + rh - th - theme.HEIGHT["footer"] - 16
        ty_start = ty_end + 20
        toast.geometry(f"+{tx}+{ty_start}")

        steps = 8
        for i in range(steps + 1):
            y = int(ty_start + (ty_end - ty_start) * i / steps)
            self.root.after(int(i * 180 / steps),
                            lambda _y=y: toast.geometry(f"+{tx}+{_y}") if toast.winfo_exists() else None)
        linger = 6000 if action else 1800
        self.root.after(linger, close)

    # ------------------------------------------------------------------ #
    # Spinner helpers                                                       #
    # ------------------------------------------------------------------ #

    def _start_label_spinner(self, lbl: ctk.CTkLabel):
        idx = [0]
        def _tick():
            if not lbl.winfo_exists():
                return
            idx[0] += 1
            lbl.configure(text=SPINNER_FRAMES[idx[0] % len(SPINNER_FRAMES)])
            job = self.root.after(80, _tick)
            self._spinner_jobs.append(job)
        _tick()

    def _stop_spinners(self):
        for job in self._spinner_jobs:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._spinner_jobs.clear()

    # ------------------------------------------------------------------ #
    # Flow: parse                                                           #
    # ------------------------------------------------------------------ #

    def _choose_pdf(self):
        path = filedialog.askopenfilename(
            title="Choose design PDF, DMP worksheet, BOM, or saved project",
            filetypes=[
                ("PDF, Excel, or project", "*.pdf *.xlsx *.dmps"),
                ("PDF files", "*.pdf"),
                ("DMP worksheet or BOM", "*.xlsx"),
                ("Saved project", "*.dmps"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self._start_input(Path(path))

    def _on_drop(self, event):
        # tkdnd hands back a Tcl list: one brace-wrapped path per file. Split it
        # properly so paths containing spaces survive, and reject multi-file drops
        # (the app processes one file at a time) with a clear message rather than a
        # mangled path.
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            path_str = event.data
            if path_str.startswith("{") and path_str.endswith("}"):
                path_str = path_str[1:-1]
            paths = [path_str]
        if len(paths) > 1:
            self._show_parse_error(
                ValueError("Please drop one file at a time."),
                title="Too many files",
            )
            return
        if paths:
            self._start_input(Path(paths[0]))

    def _start_input(self, path: Path):
        """Route by file type: .dmps resumes a saved project, .xlsx imports a
        DMP worksheet, anything else takes the PDF parse pipeline."""
        if self.editor and not self.editor.maybe_close():
            return
        # One project at a time: opening a new input closes the current one.
        self._teardown_editor()
        self.session = None
        suffix = path.suffix.lower()
        if suffix == SESSION_EXT:
            self._open_session_path(path)
        elif suffix == ".xlsx":
            self._start_load_worksheet(path)
        else:
            self._start_parse(path)

    def _start_parse(self, pdf_path: Path):
        self.pdf_path = pdf_path
        self.parsed_design = None
        self.state = "parsing"
        self._stop_spinners()
        self._show_file_card(pdf_path.name, parsing=True)

        def work():
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                searchable = ensure_searchable_pdf(pdf_path)
                original = resolve_original_pdf(pdf_path)
                return build_dmp_design_from_pdf(searchable, original, non_interactive=True)

        def on_done(design):
            if self.state != "parsing":
                return
            self._stop_spinners()
            self._show_file_card(pdf_path.name, parsing=False,
                                 school_name=design.site_info.school_name or "Unknown")
            # A PDF import starts a NEW project: never reuse the school-name
            # slot, which may hold a field-corrected project for the same site.
            self._enter_editor(Session(design=design, source_kind="pdf",
                                       source_name=pdf_path.name,
                                       path=unique_session_path(design)))

        def on_error(exc):
            if self.state != "parsing":
                return
            self.state = "idle"
            self._stop_spinners()
            self._show_parse_error(exc)

        self._run_async(work, on_done, on_error)

    def _start_load_worksheet(self, xlsx_path: Path):
        """Load a DMP worksheet or a supported equipment BOM into the editor.

        Only a DMP worksheet becomes an immediate Door Chart source. A BOM
        starts a draft and requires worksheet generation first.
        """
        self.dmp_path = xlsx_path
        self.pdf_path = None
        self.parsed_design = None
        self.state = "loading_xlsx"
        self._stop_spinners()
        self._show_file_card(xlsx_path.name, parsing=True, busy_text=" Reading Excel file…")

        def work():
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                design = parse_dmp_worksheet(xlsx_path)
                if worksheet_looks_like_dmp(design):
                    return design, None, True
                try:
                    return design, parse_bom(xlsx_path), False
                except NotBOMError:
                    return design, None, False

        def on_done(result):
            if self.state != "loading_xlsx":
                return
            self._stop_spinners()
            design, bom, is_dmp = result
            if bom is not None:
                self.dmp_path = None  # A BOM is never a generated worksheet.
                if not ask_bom_review(self.root, bom.review_text):
                    self.state = "idle"
                    return
                design = bom.design
                self._show_file_card(xlsx_path.name, parsing=False,
                                     school_name=design.site_info.school_name or "Unknown")
                self._enter_editor(Session(design=design, source_kind="bom",
                                           source_name=xlsx_path.name,
                                           path=unique_session_path(design)))
                return
            if not is_dmp:
                self.state = "idle"
                self.dmp_path = None
                self._show_parse_error(
                    ValueError(
                        "This file has no SITE INFO sheet or Master zone list — "
                        "it doesn't look like a DMP worksheet."
                    ),
                    title="Not a DMP worksheet",
                )
                return
            # Importing a worksheet starts a NEW project from that file. Give it a
            # unique session path so it never overwrites an existing saved project for
            # the same school (default_session_path keys only on the school name).
            # Drafts are accepted: a worksheet hand-finalized in Excel by a third party
            # keeps its hidden DMPStatus=DRAFT flag, and the operator still needs it.
            school = design.site_info.school_name or "Unknown"
            self._show_file_card(xlsx_path.name, parsing=False, school_name=school)
            self._enter_editor(Session(design=design, source_kind="xlsx",
                                       source_name=xlsx_path.name,
                                       path=unique_session_path(design),
                                       worksheet_path=str(xlsx_path)))

        def on_error(exc):
            if self.state != "loading_xlsx":
                return
            self.state = "idle"
            self.dmp_path = None
            self._stop_spinners()
            self._show_parse_error(exc, title="Couldn't read DMP worksheet")

        self._run_async(work, on_done, on_error)

    def _replace_pdf(self):
        if self.editor and not self.editor.maybe_close():
            return
        self.state = "idle"
        self._stop_spinners()
        self.pdf_path = None
        self.dmp_path = None
        self.parsed_design = None
        self._teardown_editor()
        self.action_section.grid_remove()
        self._show_drop_zone()

    # ------------------------------------------------------------------ #
    # Project editor                                                         #
    # ------------------------------------------------------------------ #

    def _enter_editor(self, session: Session, *, initial_tab: str = "ZONES"):
        """Open the unified editor over a session (new or loaded)."""
        # Make zones editable even when only Master rows were parsed (xlsx with
        # unevaluated Point Info formulas), and canonicalize legacy 'RSP N'
        # splitter tokens so validation only flags hand-typed regressions.
        ensure_editable_zones(session.design)
        normalize_rsp_tokens(session.design)
        normalize_zone_descriptions(session.design)
        ensure_explicit_topology(session.design)
        self.session = session
        self.parsed_design = session.design  # generation flows read this
        self.state = "editing"

        self._teardown_editor()
        self.editor = EditorFrame(
            self.editor_section, self.root, session,
            on_generate_worksheet=self._generate_worksheet,
            on_generate_chart=self._generate_door_chart,
            on_generate_remotelink=self._generate_remotelink,
            on_generate_riser=self._generate_riser,
            on_toggle_fullscreen=self._toggle_fullscreen,
            on_status_change=self._on_editor_status,
            on_validation_change=self._on_editor_validation,
            initial_tab=initial_tab,
        )
        self.editor.grid(row=0, column=0, sticky="nsew")
        self._sync_fullscreen_controls()
        if session.saved_at is None:
            # Fresh parse: seed the per-machine defaults the old form offered.
            self.editor.prefill_site_defaults(load_prefs())
        if (session.source_kind == "xlsx" and session.saved_at is None
                and session.worksheet_path and not session.worksheet_fingerprint):
            # The imported worksheet IS the design as of right now (machine
            # defaults included), so the door chart treats it as current.
            record_worksheet(session, Path(session.worksheet_path),
                             worksheet_fingerprint(session.design), update_file=False)
        self._show_editor_surface()
        self._set_toolbar_enabled(True)
        if session.source_name:
            self._source_lbl.configure(text=f"from {session.source_name}")
        self._show_output_dir_status()

    def _show_editor_surface(self):
        """Full-bleed editor; flow column hidden."""
        self._cancel_recent_poll()
        self._flow_host.grid_remove()
        self.action_section.grid_remove()
        self.editor_section.grid(row=0, column=0, sticky="nsew",
                                 padx=14, pady=(10, 8))

    def _teardown_editor(self):
        if self.editor is not None:
            self.editor.destroy()
            self.editor = None
        self.editor_section.grid_remove()
        self._set_toolbar_enabled(False)
        self._set_project_title(None)
        self._source_lbl.configure(text="")
        self._outdir_lbl.configure(text="")

    def _open_session_path(self, path: Path):
        """Open a saved .dmps project, offering crash recovery when present."""
        if self.editor and not self.editor.maybe_close():
            return
        try:
            session = None
            rec_time = pending_recovery(path)
            if rec_time and messagebox.askyesno(
                "Recover unsaved changes?",
                f"Unsaved changes from {short_datetime(rec_time)} "
                "were found for this project (the app may have closed "
                "unexpectedly).\n\nRecover them?",
            ):
                try:
                    session = load_recovery(path)
                except SessionLoadError as exc:
                    # A damaged backup must never lock the project: keep it
                    # aside for inspection and open the last saved version.
                    set_aside_recovery(path)
                    messagebox.showwarning(
                        "Couldn't recover unsaved changes",
                        f"{exc}\n\nOpening the last saved version instead.",
                    )
            if session is None:
                clear_recovery(path)
                session = load_session(path)
        except SessionLoadError as exc:
            self._show_parse_error(exc, title="Couldn't open project")
            return
        self._stop_spinners()
        self.pdf_path = None
        self.dmp_path = None
        self._show_file_card(path.name, parsing=False,
                             school_name=session.design.site_info.school_name or "")
        self._enter_editor(session)

    def _save_shortcut(self, _event=None):
        if self.state == "editing" and self.editor:
            self.editor.save()

    def _save_as(self) -> bool:
        """Choose a new project file and use the editor's normal save lifecycle."""
        if self.state != "editing" or self.editor is None or self.session is None:
            return False
        target = filedialog.asksaveasfilename(
            parent=self.root,
            title="Save As — only projects in Sessions appear in Open Recent",
            initialdir=str(sessions_dir()),
            initialfile=default_session_path(self.session.design).name,
            defaultextension=SESSION_EXT,
            filetypes=[("Saved project", "*.dmps"), ("All files", "*.*")],
        )
        return self.editor.save(Path(target)) if target else False

    def _on_ui_exception(self, exc_type, exc, tb):
        import traceback as _tb
        detail = "".join(_tb.format_exception(exc_type, exc, tb))
        with contextlib.suppress(Exception):
            self._redirector.write(f"\n=== UI error ===\n{detail}")
        with contextlib.suppress(Exception):
            with open(output_dir() / "debug.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n=== UI error ===\n{detail}")
        messagebox.showerror(
            "Unexpected error",
            f"Something went wrong in the interface:\n\n{exc}\n\n"
            "Your project data is unaffected — save it, then check the "
            "terminal panel for details.",
        )

    # ------------------------------------------------------------------ #
    # Generation — in-editor, repeatable, revision-numbered                 #
    # ------------------------------------------------------------------ #
    #
    # Generation is a background action, not a mode: the editor stays up,
    # both buttons disable while a run is in flight, and each run writes the
    # next {slug}_dmp_revN.xlsx / {slug}_door_chart_revN.xlsx so the tech can
    # print, review with the superintendent, edit, and regenerate at will.

    def _school_slug(self) -> str:
        return _slugify(self.session.design.site_info.school_name or "output")

    def _door_chart_source(self) -> tuple[Path | None, str]:
        """The worksheet a door chart would be built from, and whether it
        matches the project: 'current', 'stale', or 'unknown' (found by school
        name; this project never recorded making it)."""
        session = self.session
        if session is None:
            return None, "unknown"
        if session.worksheet_path and Path(session.worksheet_path).exists():
            fresh = worksheet_fingerprint(session.design) == session.worksheet_fingerprint
            return Path(session.worksheet_path), "current" if fresh else "stale"
        # A manual/BOM project must generate its own worksheet; a matching
        # school slug on disk can belong to a different project.
        if session.source_kind in {"manual", "bom"}:
            return None, "unknown"
        # Projects saved before worksheet tracking, or whose worksheet moved.
        return latest_rev_path(self.output_dir, f"{self._school_slug()}_dmp"), "unknown"

    def _latest_worksheet_path(self) -> Path | None:
        return self._door_chart_source()[0]

    def _confirm_chart_source(self, src: Path, status: str) -> str:
        """Ask before building a door chart from a worksheet that may not match
        the project. Returns 'regenerate', 'use', or 'cancel'."""
        if status == "stale":
            title = "Worksheet is out of date"
            body = (f"You've changed this project since {src.name} was made. "
                    "The door chart is built from that file, so it won't "
                    "include those changes.")
        else:
            title = "Check the worksheet"
            body = (f"This project has no record of making a worksheet. The newest "
                    f"one saved for this school is {src.name}, but it may belong "
                    "to a different project or be out of date.")
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(title)
        dlg.geometry("560x230")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        choice = "cancel"
        ctk.CTkLabel(dlg, text=title, font=theme.ui_font(16, "bold"),
                     text_color=theme.TEXT).pack(anchor="w", padx=20, pady=(20, 8))
        ctk.CTkLabel(dlg, text=body, wraplength=520, justify="left", anchor="w",
                     text_color=theme.TEXT_SECOND).pack(fill="x", padx=20)

        def pick(value):
            nonlocal choice
            choice = value
            dlg.destroy()

        buttons = ctk.CTkFrame(dlg, fg_color="transparent")
        buttons.pack(fill="x", side="bottom", padx=20, pady=16)
        ctk.CTkButton(buttons, text="Regenerate worksheet first", width=210,
                      command=lambda: pick("regenerate")).pack(side="right")
        ctk.CTkButton(buttons, text="Use this file anyway", width=160,
                      fg_color=theme.SURFACE_CHIP, text_color=theme.TEXT,
                      command=lambda: pick("use")).pack(side="right", padx=8)
        ctk.CTkButton(buttons, text="Cancel", width=80,
                      command=dlg.destroy).pack(side="left")
        dlg.bind("<Escape>", lambda _event: dlg.destroy())
        self.root.wait_window(dlg)
        return choice

    def _set_generating(self, which: str | None):
        self._generating = which
        if self.editor is not None:
            self.editor.set_generating(which)

    def _save_before_generating(self, prompt: str) -> bool:
        """Offer to save unsaved edits before an export.

        Returns False when the export must stop: the user chose Save and it
        failed (the editor has already said why). Choosing not to save still
        generates from what's on screen."""
        if not self.editor.dirty:
            return True
        if not messagebox.askyesno("Save project?", prompt):
            return True
        return self.editor.save()

    def _generate_worksheet(self, *, then=None):
        """Generate the next worksheet revision without leaving the editor.

        Validation warns but never blocks — the printed sheet is itself a
        review pass with the superintendent."""
        if self.state != "editing" or not self.session or not self.editor \
                or self._generating is not None:
            return
        if not getattr(self.editor, 'generation_allowed', lambda: True)():
            return
        if not self._save_before_generating("Save the project before generating?"):
            return

        def proceed():
            session = self.session
            design = copy.deepcopy(session.design)
            project_legacy_topology(design)
            sync_master_zones(design)
            # Persist the per-machine site defaults (tech, IP, ...). Phone and
            # install date are deliberately excluded: phone is school-specific
            # (auto-looked-up per site), and a remembered install date is always
            # stale on the next project — it defaults to today at import instead.
            prefs = load_prefs()
            prefs.pop("install_date", None)  # drop any value saved by older builds
            save_prefs({**prefs,
                        "install_tech": design.site_info.install_tech or "",
                        "ip_address": design.site_info.ip_address or "",
                        "default_gateway": design.site_info.default_gateway or ""})

            out_dir = self.output_dir
            pdf_path = self.pdf_path
            slug = self._school_slug()
            self._set_generating("worksheet")

            def work():
                # PDF prep only applies when the source was a PDF; imported
                # worksheets and saved sessions write straight from the design.
                if pdf_path is not None:
                    ensure_searchable_pdf(pdf_path)
                out_dir.mkdir(parents=True, exist_ok=True)
                out_path = next_rev_path(out_dir, f"{slug}_dmp")
                # Fingerprint before writing: the writer fills in details on
                # its copy, and the record must match the project, not that.
                fingerprint = worksheet_fingerprint(design)
                with contextlib.redirect_stdout(self._redirector), \
                     contextlib.redirect_stderr(self._redirector):
                    write_dmp_xlsx(design, DEFAULT_TEMPLATE, out_path)
                return out_path, fingerprint

            def on_done(result):
                out_path, fingerprint = result
                self._set_generating(None)
                if self.session is session:
                    self.dmp_path = out_path
                    record_worksheet(session, out_path, fingerprint,
                                     update_file=not self.editor.dirty)
                rev = out_path.stem.rsplit("_rev", 1)[-1]
                self._show_toast(
                    f"Worksheet rev {rev} ready",
                    action=("Open", lambda: open_file(out_path)),
                    meta=f"{out_path.name} · {len(design.zones)} zones",
                    folder=out_path)
                if then is not None and self.session is session:
                    # Only after a successful write for this same project, so a
                    # failed or cancelled worksheet can't loop back into the chart.
                    self.root.after(0, then)

            def on_error(exc):
                self._set_generating(None)
                messagebox.showerror("Worksheet generation failed", str(exc))

            self._run_async(work, on_done, on_error)

        readiness = worksheet_readiness_issues(self.session.design, self.session)
        note = "\n".join(issue.message for issue in readiness) if readiness else None
        self.editor.show_issues_dialog(proceed, proceed_label="Generate anyway", note=note)

    def _choose_riser_outputs(self):
        """Choose files while retaining the application's saved output folder."""
        dlg = ctk.CTkToplevel(self.root)
        dlg.title("Generate Riser")
        dlg.geometry("520x340")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        dlg.grab_set()
        result = None
        saved = load_prefs().get("riser_formats", ["11x17"])
        if not isinstance(saved, list) or not any(
                fmt in saved for fmt in ("11x17", "24x36", "svg")):
            saved = ["11x17"]
        ctk.CTkLabel(dlg, text="Choose the files to generate",
                     font=theme.ui_font(16, "bold")).pack(anchor="w", padx=20, pady=(20, 12))
        choices = {}
        for fmt, label in (("11x17", "11×17 PDF"), ("24x36", "24×36 PDF"),
                           ("svg", "Editable SVG")):
            var = tk.BooleanVar(master=dlg, value=fmt in saved)
            choices[fmt] = var
            ctk.CTkCheckBox(dlg, text=label, variable=var).pack(
                anchor="w", padx=20, pady=6)
        folder = ctk.CTkLabel(dlg, text=f"Save to: {self.output_dir}",
                             wraplength=470, anchor="w", justify="left")
        folder.pack(fill="x", padx=20, pady=(12, 0))

        def change_folder():
            self._choose_output_dir()
            folder.configure(text=f"Save to: {self.output_dir}")
            dlg.lift()

        def generate():
            nonlocal result
            selected = [fmt for fmt, var in choices.items() if var.get()]
            if not selected:
                messagebox.showinfo("Choose an output", "Select at least one file format.", parent=dlg)
                return
            save_prefs({**load_prefs(), "riser_formats": selected})
            result = selected
            dlg.destroy()

        buttons = ctk.CTkFrame(dlg, fg_color="transparent")
        buttons.pack(fill="x", padx=20, pady=16)
        ctk.CTkButton(buttons, text="Change folder…", width=130,
                      command=change_folder).pack(side="left")
        ctk.CTkButton(buttons, text="Generate", width=100,
                      command=generate).pack(side="right")
        ctk.CTkButton(buttons, text="Cancel", width=80,
                      command=dlg.destroy).pack(side="right", padx=8)
        dlg.bind("<Escape>", lambda _event: dlg.destroy())
        self.root.wait_window(dlg)
        return result

    def _generate_riser(self):
        """Generate only the selected riser files in the saved output folder."""
        if self.state != "editing" or not self.session or not self.editor \
                or self._generating is not None:
            return
        if not getattr(self.editor, 'generation_allowed', lambda: True)():
            return
        formats = self._choose_riser_outputs()
        if not formats:
            return
        self.editor.flush_design_refresh()
        if not self._save_before_generating(
                "Save the project before generating the riser?"):
            return

        design = copy.deepcopy(self.session.design)
        if design.riser_document is None or not design.riser_document.elements:
            from riser_presentation import layout_presentation
            design.riser_document = layout_presentation(design, title_source=design.riser_document)
        sync_riser_document(design, design.riser_document)
        issues = validate_riser(design, design.riser_document)
        if issues:
            lines = [f"• {issue.message}" for issue in issues[:12]]
            if len(issues) > 12:
                lines.append(f"• …and {len(issues) - 12} more")
            if not messagebox.askyesno(
                    "Riser validation warnings",
                    "Review these warnings in the RISER tab:\n\n" + "\n".join(lines) +
                    "\n\nGenerate anyway?"):
                self.editor.tabs.set("RISER")
                return

        out_dir = self.output_dir
        document = design.riser_document
        self._set_generating("riser")

        def work():
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                return generate_riser_bundle(design, document, out_dir, formats=formats)

        def on_done(paths):
            self._set_generating(None)
            first = paths[0]
            revision = first.stem.split("_riser_rev", 1)[-1].split("_", 1)[0]
            label = {"11x17": "11×17 PDF", "24x36": "24×36 PDF", "svg": "SVG"}[formats[0]]
            self._show_toast(
                f"Riser rev {revision} ready",
                action=(f"Open {label}", lambda: open_file(first)),
                meta=" · ".join(path.name for path in paths),
                folder=first)

        def on_error(exc):
            self._set_generating(None)
            messagebox.showerror("Riser generation failed", str(exc))

        self._run_async(work, on_done, on_error)

    def _generate_door_chart(self):
        """Generate the next door-chart revision from the newest worksheet."""
        if self.state != "editing" or not self.session or not self.editor \
                or self._generating is not None:
            return
        if not getattr(self.editor, 'generation_allowed', lambda: True)():
            return
        src, status = self._door_chart_source()
        if src is None:
            messagebox.showinfo(
                "No worksheet yet",
                "Generate a worksheet first — the door chart is built from it.")
            return
        # The chart reads the worksheet FILE, so editor changes newer than
        # that file won't be in it. Warn (never block) when that's the case.
        if status != "current":
            choice = self._confirm_chart_source(src, status)
            if choice == "regenerate":
                self._generate_worksheet(then=self._generate_door_chart)
                return
            if choice != "use":
                return

        out_dir = self.output_dir
        self._set_generating("chart")

        def work():
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                dmp_design = parse_dmp_worksheet(src)
            school_slug = _slugify(dmp_design.site_info.school_name or "output")
            out_dir.mkdir(parents=True, exist_ok=True)
            chart_output = next_rev_path(out_dir, f"{school_slug}_door_chart")
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                warnings = inject(DOOR_CHART_TEMPLATE, dmp_design, chart_output)
            return chart_output, warnings

        def on_done(result):
            chart_path, warnings = result
            self._set_generating(None)
            self.door_chart_path = chart_path
            rev = chart_path.stem.rsplit("_rev", 1)[-1]
            meta = f"{chart_path.name} · from {src.name}"
            if warnings:
                # Never silent: zones the template cannot hold would otherwise just
                # be missing from the chart with nothing said.
                count = len(warnings)
                meta = (f"⚠ {count} warning{'s' if count != 1 else ''} · "
                        f"{chart_path.name}")
                messagebox.showwarning("Door chart warnings", "\n\n".join(warnings))
            self._show_toast(
                f"Door chart rev {rev} ready",
                action=("Open", lambda: open_file(chart_path)),
                meta=meta,
                folder=chart_path)

        def on_error(exc):
            self._set_generating(None)
            messagebox.showerror("Door chart generation failed", str(exc))

        self._run_async(work, on_done, on_error)

    # ------------------------------------------------------------------ #
    # RemoteLink account                                                    #
    # ------------------------------------------------------------------ #

    def _generate_remotelink(self):
        """Generate an encrypted RemoteLink `.xml` account from the design.

        Portable (any OS) — the operator imports the `.xml` into RemoteLink."""
        if self.state != "editing" or not self.session or not self.editor \
                or self._generating is not None:
            return
        if not getattr(self.editor, 'generation_allowed', lambda: True)():
            return
        readiness = remotelink_readiness_issues(self.session.design, self.session.remotelink)
        hard_issues = [issue for issue in readiness if issue.severity == "error"]
        if hard_issues:
            messagebox.showinfo("RemoteLink not ready", "\n".join(i.message for i in hard_issues))
            return
        if readiness:
            messagebox.showinfo("RemoteLink configuration warnings",
                                "\n".join(i.message for i in readiness))
        if not self._save_before_generating("Save the project before generating?"):
            return
        self._show_remotelink_dialog()

    def _show_remotelink_dialog(self):
        """Review the saved configuration and prompt only for encryption."""
        design = copy.deepcopy(self.session.design)
        config = copy.deepcopy(self.session.remotelink)
        sync_master_zones(design)
        resolved = resolve_config(config, design)

        dlg = ctk.CTkToplevel(self.root)
        dlg.title("Generate RemoteLink Account")
        dlg.geometry("680x620")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        dlg.grab_set()

        ctk.CTkLabel(dlg, text="Generate RemoteLink Account",
                     font=theme.ui_font(16, "bold"),
                     text_color=theme.TEXT).pack(
            anchor="w", padx=20, pady=(18, 2))
        ctk.CTkLabel(
            dlg, text="Review the programmed account, then choose its import passphrase.",
            font=theme.ui_font(theme.SIZE["chip"]),
            text_color=theme.TEXT_SECOND).pack(anchor="w", padx=20, pady=(0, 10))

        form = ctk.CTkFrame(dlg, fg_color="transparent")
        form.pack(fill="x", padx=20)
        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=1)

        for column, (label, value) in enumerate((
            ("Account number", resolved.account_num),
            ("Receiver number", resolved.receiver_num),
        )):
            ctk.CTkLabel(form, text=label, text_color=theme.TEXT_TERTIARY,
                         font=theme.ui_font(theme.SIZE["label"])).grid(
                row=0, column=column, sticky="w",
                padx=(0 if column == 0 else 6, 0))
            ctk.CTkEntry(
                form, fg_color=theme.SURFACE_SUBTLE,
                border_color=theme.BORDER, text_color=theme.TEXT_SECOND,
                corner_radius=theme.RADIUS["button"],
                state="disabled",
            ).grid(row=1, column=column, sticky="ew",
                   padx=(0 if column == 0 else 6, 6 if column == 0 else 0),
                   pady=(2, 8))
            entry = form.grid_slaves(row=1, column=column)[0]
            entry.configure(state="normal")
            entry.insert(0, value)
            entry.configure(state="disabled")

        ctk.CTkLabel(form, text="Passphrase", text_color=theme.TEXT,
                     font=theme.ui_font(theme.SIZE["body"])).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 2))
        pass_var = ctk.StringVar(dlg, value="")
        ctk.CTkEntry(form, textvariable=pass_var, show="•",
                     fg_color=theme.SURFACE, border_color=theme.BORDER_STRONG,
                     text_color=theme.TEXT,
                     corner_radius=theme.RADIUS["button"]).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8))

        receipt_error = None
        try:
            receipt_text = preview_account_summary(
                design, config,
                resource_path("remotelink_account_template.xml"),
            )
        except Exception as exc:
            receipt_error = exc
            receipt_text = f"Receipt unavailable\n===================\n{exc}"
        receipt = ctk.CTkTextbox(
            dlg, wrap="word", fg_color=theme.SURFACE,
            text_color=theme.TEXT, border_width=1, border_color=theme.BORDER,
            corner_radius=theme.RADIUS["card"],
            font=theme.mono_font(theme.SIZE["chip"]),
        )
        receipt.pack(fill="both", expand=True, padx=20, pady=(8, 0))
        receipt.insert("1.0", receipt_text)
        receipt.configure(state="disabled")

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=16)
        secondary_button(btns, "Cancel", dlg.destroy, width=90).pack(side="left")

        def submit():
            passphrase = pass_var.get()
            if not passphrase:
                messagebox.showerror(
                    "Passphrase needed",
                    "Enter the export passphrase — you'll type the same one when "
                    "importing into RemoteLink.", parent=dlg)
                return
            dlg.destroy()
            self._run_generate_remotelink(passphrase)

        generate_button = primary_button(btns, "Generate", submit, width=120)
        if receipt_error is not None:
            generate_button.configure(state="disabled")
        generate_button.pack(side="right")

    def _run_generate_remotelink(self, passphrase):
        design = copy.deepcopy(self.session.design)
        config = copy.deepcopy(self.session.remotelink)
        sync_master_zones(design)
        out_dir = self.output_dir
        template_path = resource_path("remotelink_account_template.xml")
        self._set_generating("remotelink")

        def work():
            out_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.redirect_stdout(self._redirector), \
                 contextlib.redirect_stderr(self._redirector):
                return generate_configured_account_xml(
                    design, config,
                    template_path=template_path, passphrase=passphrase,
                    out_dir=out_dir)

        def on_done(path):
            self._set_generating(None)
            account_num = resolve_config(
                config, design).account_num
            self._show_toast(
                f"RemoteLink account {account_num} ready",
                action=("Open", lambda: open_file(path)),
                meta=f"{Path(path).name} · summary .txt beside it",
                folder=Path(path))

        def on_error(exc):
            self._set_generating(None)
            messagebox.showerror("RemoteLink account generation failed", str(exc))

        self._run_async(work, on_done, on_error)

    # ------------------------------------------------------------------ #
    # Reset                                                                 #
    # ------------------------------------------------------------------ #

    def _create_new_project(self):
        """Keep the current project alive until a blank project is safely saved."""
        if self._creating_project:
            return
        if self._generating is not None or self.state in {"parsing", "loading_xlsx"}:
            messagebox.showinfo("Work in progress",
                                "Wait for the current import or generation to finish "
                                "before creating a project.")
            return
        self._creating_project = True
        close_guard_passed = False
        replacement_saved = False
        guarded_editor = guarded_editor_session = None
        try:
            prefs = load_prefs()
            result = ask_new_project(self.root, prepared_by=prefs.get("install_tech", ""))
            if result is None:
                return
            # Modal waits still service Tk callbacks and menu shortcuts.
            if self._generating is not None or self.state in {"parsing", "loading_xlsx"}:
                messagebox.showinfo("Work in progress",
                                    "Wait for the current import or generation to finish "
                                    "before creating a project.")
                return
            guarded_editor, guarded_session = self.editor, self.session
            guarded_editor_session = guarded_editor.session if guarded_editor else None
            if guarded_editor and not guarded_editor.maybe_close():
                return
            close_guard_passed = True
            # The dirty-close dialog also services callbacks. Do not replace a
            # different project, or race work that started during that wait.
            if (self.editor is not guarded_editor or self.session is not guarded_session
                    or (guarded_editor and guarded_editor.session is not guarded_editor_session)):
                return
            if self._generating is not None or self.state in {"parsing", "loading_xlsx"}:
                messagebox.showinfo("Work in progress",
                                    "Wait for the current import or generation to finish "
                                    "before creating a project.")
                return
            site, title_updates = result
            for field, value in _site_defaults(prefs).items():
                if value and not (getattr(site, field, None) or "").strip():
                    setattr(site, field, value)
            session = create_blank_session(site, title_block_updates=title_updates)
            session.path = unique_session_path(session.design)
            save_session(session)
            replacement_saved = True
        except Exception as exc:
            messagebox.showerror("Create New Project", f"Couldn't create the project: {exc}")
            return
        finally:
            self._creating_project = False
            if (close_guard_passed and not replacement_saved and guarded_editor
                    and self.editor is guarded_editor
                    and guarded_editor.session is guarded_editor_session and guarded_editor.dirty):
                # Discard clears recovery. Restore only the retained dirty close
                # target, without adding an edit or touching a replacement.
                guarded_editor._schedule_recovery(write_now=True)
        self.pdf_path = None
        self.dmp_path = None
        self.door_chart_path = None
        self._enter_editor(session, initial_tab="RISER")

    def _process_another(self):
        if self._generating is not None:
            messagebox.showinfo("Generation in progress",
                                "Wait for the current generation to finish "
                                "before closing the project.")
            return
        if self.editor and not self.editor.maybe_close():
            return
        self.pdf_path = None
        self.dmp_path = None
        self.door_chart_path = None
        self.parsed_design = None
        self.session = None
        self.state = "idle"
        self._stop_spinners()
        self._teardown_editor()
        self.action_section.grid_remove()
        self._show_drop_zone()

    # ------------------------------------------------------------------ #
    # Async runner                                                          #
    # ------------------------------------------------------------------ #

    def _run_async(self, work_fn, on_done, on_error):
        def runner():
            try:
                result = work_fn()
                self.root.after(0, on_done, result)
            except Exception as exc:
                import traceback as _tb
                try:
                    with open(output_dir() / "debug.log", "a", encoding="utf-8") as fh:
                        fh.write("\n=== exception in _run_async ===\n")
                        _tb.print_exc(file=fh)
                except Exception:
                    pass
                self.root.after(0, on_error, exc)
        threading.Thread(target=runner, daemon=True).start()

    # ------------------------------------------------------------------ #
    # Close guard                                                           #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Auto-update                                                          #
    # ------------------------------------------------------------------ #

    def _check_for_updates(self, silent: bool = True):
        """Query GitHub for the latest release on a background thread.

        silent=True (launch check) throttles to once/day and stays quiet unless a
        newer, non-skipped release exists. silent=False (Help menu) always reports.
        """
        if silent and load_prefs().get("last_update_check") == date.today().isoformat():
            return

        def work():
            info = updater.fetch_latest()
            self.root.after(0, lambda: self._on_update_info(info, silent))

        threading.Thread(target=work, daemon=True).start()

    def _on_update_info(self, info, silent: bool):
        if info is None:
            if not silent:
                messagebox.showinfo(
                    "Check for Updates",
                    "Couldn't reach the update server. Please try again later.")
            return

        prefs = load_prefs()
        prefs["last_update_check"] = date.today().isoformat()
        save_prefs(prefs)

        if not updater.is_newer(info["version"], updater.current_version()):
            if not silent:
                messagebox.showinfo(
                    "Check for Updates",
                    f"You're up to date (v{updater.current_version_str()}).")
            return

        if silent and prefs.get("skip_version") == info["tag"]:
            return

        self._show_update_dialog(info)

    def _show_update_dialog(self, info):
        if self._update_dialog is not None and self._update_dialog.winfo_exists():
            self._update_dialog.lift()
            return

        dlg = ctk.CTkToplevel(self.root)
        self._update_dialog = dlg
        dlg.title("Update Available")
        dlg.geometry("460x420")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        dlg.protocol("WM_DELETE_WINDOW", lambda: self._close_update_dialog())

        cur = updater.current_version_str()
        ctk.CTkLabel(
            dlg, text=f"Version {info['tag'].lstrip('v')} is available",
            font=theme.ui_font(16, "bold"), text_color=theme.TEXT).pack(
            padx=20, pady=(20, 2))
        ctk.CTkLabel(dlg, text=f"You have v{cur}.",
                     font=theme.ui_font(theme.SIZE["chip"]),
                     text_color=theme.TEXT_SECOND).pack(padx=20, pady=(0, 10))

        notes = ctk.CTkTextbox(
            dlg, height=200, wrap="word", fg_color=theme.SURFACE,
            text_color=theme.TEXT, border_width=1, border_color=theme.BORDER,
            corner_radius=theme.RADIUS["card"],
            font=theme.ui_font(theme.SIZE["chip"]))
        notes.pack(fill="both", expand=True, padx=20)
        notes.insert("1.0", info["notes"] or "See the release page for details.")
        notes.configure(state="disabled")

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=16)

        def skip():
            # Silence the *automatic* prompt for this release only. The Help-menu
            # "Check for Updates…" ignores skip_version, so a manual update still works.
            prefs = load_prefs()
            prefs["skip_version"] = info["tag"]
            save_prefs(prefs)
            self._close_update_dialog()

        # "Later" just closes — the once-a-day launch check re-prompts on the next
        # run. Only "Skip this version" suppresses this release for good.
        ghost_button(btns, "Skip this version", skip, width=130).pack(side="left")
        secondary_button(btns, "Later", self._close_update_dialog,
                         width=80).pack(side="left", padx=(8, 0))

        if updater.can_self_update() and info["asset_url"]:
            primary_button(btns, "Update Now",
                           lambda: self._start_update(info, dlg, btns),
                           width=120).pack(side="right")
        else:
            # Dev run or missing asset — fall back to the download page.
            primary_button(
                btns, "Open Download Page",
                lambda: (webbrowser.open(info["html_url"]),
                         self._close_update_dialog()),
                width=160).pack(side="right")

    def _close_update_dialog(self):
        if self._update_dialog is not None and self._update_dialog.winfo_exists():
            self._update_dialog.destroy()
        self._update_dialog = None

    # ------------------------------------------------------------------ #
    # In-app help                                                          #
    # ------------------------------------------------------------------ #

    def _show_inspect_remotelink_dialog(self):
        """Inspect any encrypted account export without requiring a project."""
        dlg = ctk.CTkToplevel(self.root)
        dlg.title("Inspect RemoteLink Account")
        dlg.geometry("700x620")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        # Deliberately no grab_set: this window opens native file dialogs.

        ctk.CTkLabel(
            dlg, text="Inspect RemoteLink Account",
            font=theme.ui_font(16, "bold"), text_color=theme.TEXT,
        ).pack(anchor="w", padx=20, pady=(18, 2))
        ctk.CTkLabel(
            dlg,
            text="Decrypts a local export for review. The account file is never changed.",
            font=theme.ui_font(theme.SIZE["chip"]),
            text_color=theme.TEXT_SECOND,
        ).pack(anchor="w", padx=20, pady=(0, 10))

        form = ctk.CTkFrame(dlg, fg_color="transparent")
        form.pack(fill="x", padx=20)
        form.columnconfigure(0, weight=1)
        path_var = ctk.StringVar(value="")
        pass_var = ctk.StringVar(dlg, value="")

        ctk.CTkLabel(form, text="Encrypted account export",
                     text_color=theme.TEXT_TERTIARY,
                     font=theme.ui_font(theme.SIZE["label"])).grid(
                         row=0, column=0, sticky="w")
        path_entry = ctk.CTkEntry(
            form, textvariable=path_var, fg_color=theme.SURFACE,
            border_color=theme.BORDER_STRONG, text_color=theme.TEXT,
            corner_radius=theme.RADIUS["button"],
        )
        path_entry.grid(row=1, column=0, sticky="ew", pady=(2, 8))

        def browse():
            selected = filedialog.askopenfilename(
                parent=dlg, title="Choose a RemoteLink account export",
                filetypes=[("RemoteLink export", "*.xml"),
                           ("All files", "*.*")],
            )
            if selected:
                path_var.set(selected)

        secondary_button(form, "Browse…", browse, width=90).grid(
            row=1, column=1, padx=(8, 0), pady=(2, 8))
        ctk.CTkLabel(form, text="Passphrase", text_color=theme.TEXT_TERTIARY,
                     font=theme.ui_font(theme.SIZE["label"])).grid(
                         row=2, column=0, sticky="w")
        ctk.CTkEntry(
            form, textvariable=pass_var, show="•", fg_color=theme.SURFACE,
            border_color=theme.BORDER_STRONG, text_color=theme.TEXT,
            corner_radius=theme.RADIUS["button"],
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 8))

        result = ctk.CTkTextbox(
            dlg, wrap="word", fg_color=theme.SURFACE,
            text_color=theme.TEXT, border_width=1, border_color=theme.BORDER,
            corner_radius=theme.RADIUS["card"],
            font=theme.mono_font(theme.SIZE["chip"]),
        )
        result.pack(fill="both", expand=True, padx=20, pady=(4, 8))
        result.insert("1.0", "Choose an encrypted RemoteLink .xml export to inspect.")
        result.configure(state="disabled")
        state = {"text": "", "account": ""}

        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=(0, 16))
        close_btn = ghost_button(btns, "Close", dlg.destroy, width=80)
        close_btn.pack(side="left")
        save_btn = secondary_button(btns, "Save Summary…", width=125)
        save_btn.configure(state="disabled")
        save_btn.pack(side="right", padx=(8, 0))

        def save_summary():
            if not state["text"]:
                return
            selected = filedialog.asksaveasfilename(
                parent=dlg, title="Save RemoteLink account summary",
                defaultextension=".txt",
                initialfile=f"{state['account'] or 'remotelink'}_remotelink_summary.txt",
                filetypes=[("Text file", "*.txt")],
            )
            if selected:
                Path(selected).write_text(state["text"], encoding="utf-8")

        save_btn.configure(command=save_summary)

        def inspect():
            path = Path(path_var.get().strip())
            if not path.is_file():
                messagebox.showerror(
                    "Couldn't inspect account", "Choose an existing account export.",
                    parent=dlg,
                )
                return
            try:
                summary = inspect_account(path, pass_var.get())
            except (InjectorError, OSError) as exc:
                messagebox.showerror(
                    "Couldn't inspect account", str(exc), parent=dlg,
                )
                return
            text = render_text(summary)
            result.configure(state="normal")
            result.delete("1.0", "end")
            result.insert("1.0", text)
            result.configure(state="disabled")
            state.update(text=text, account=summary.account_num)
            save_btn.configure(state="normal")

        primary_button(btns, "Inspect", inspect, width=90).pack(side="right")

    def _show_help_text(self, title: str, body: str):
        """Read-only help window — same shell as the update dialog."""
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(title)
        dlg.geometry("560x520")
        dlg.configure(fg_color=theme.APP_BG)
        dlg.transient(self.root)
        ctk.CTkLabel(dlg, text=title, font=theme.ui_font(16, "bold"),
                     text_color=theme.TEXT).pack(
            anchor="w", padx=20, pady=(18, 8))
        box = ctk.CTkTextbox(
            dlg, wrap="word", fg_color=theme.SURFACE, text_color=theme.TEXT,
            border_width=1, border_color=theme.BORDER,
            corner_radius=theme.RADIUS["card"],
            font=theme.ui_font(theme.SIZE["chip"]))
        box.pack(fill="both", expand=True, padx=20, pady=(0, 8))
        box.insert("1.0", body)
        box.configure(state="disabled")
        primary_button(dlg, "Close", dlg.destroy, width=90).pack(pady=(0, 16))

    def _show_workflow_help(self):
        self._show_help_text("Field-Edit Workflow", _WORKFLOW_HELP)

    def _show_shortcuts_help(self):
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        rows = [
            (f"{mod}+N", "Create New Project"),
            (f"{mod}+O", "Open a PDF, worksheet, or saved project"),
            (f"{mod}+S", "Save the project (.dmps)"),
            (f"{mod}+E", "Generate the DMP worksheet (next revision)"),
            (f"{mod}+D", "Generate the door chart (next revision)"),
            (f"{mod}+R", "Generate the vector riser bundle (next revision)"),
            ("Ctrl+Cmd+F / F11" if sys.platform == "darwin" else "F11",
             "Enter or exit full screen (Escape also exits)"),
            ("Delete / Backspace", "Hide selected callout; delete markup; confirm wire/device removal"),
            ("Arrow keys", "Nudge selected riser objects on the grid"),
            ("Double-click / Return / F2", "Edit the selected zone cell"),
            ("Escape", "Cancel a zone edit, riser drag, connection, or layout preview"),
        ]
        body = "\n".join(f"{k:<28}{v}" for k, v in rows)
        self._show_help_text("Keyboard Shortcuts", body)

    def _open_readme(self):
        """Open the bundled README if present, else the online copy."""
        local = resource_path("README.md")
        if local.exists():
            webbrowser.open(local.as_uri())
        else:
            webbrowser.open(f"https://github.com/{updater.REPO}/blob/main/README.md")

    def _start_update(self, info, dlg, btns):
        """Download the new build with a progress bar, then swap + relaunch."""
        for child in btns.winfo_children():
            child.destroy()
        status = ctk.CTkLabel(btns, text="Downloading…", text_color=theme.TEXT,
                              font=theme.ui_font(theme.SIZE["chip"]))
        status.pack(side="left")
        bar = ctk.CTkProgressBar(btns, width=200, progress_color=theme.ACCENT,
                                 fg_color=theme.SURFACE_CHIP)
        bar.set(0)
        bar.pack(side="right")

        def progress(frac):
            self.root.after(0, lambda: bar.set(frac) if bar.winfo_exists() else None)

        def work():
            zip_path = Path(tempfile.mkdtemp(prefix="dmp_dl_")) / "update.zip"
            try:
                updater.download(info["asset_url"], zip_path, progress)
                updater.verify_download(zip_path, info.get("asset_digest"))
                staged = updater.stage_update(zip_path)
            except Exception as exc:
                msg = str(exc) or type(exc).__name__  # `exc` is unbound once this block ends
                self.root.after(0, lambda: self._update_failed(msg))
                return
            finally:
                shutil.rmtree(zip_path.parent, ignore_errors=True)
            if staged is None:
                self.root.after(0, lambda: self._update_failed(
                    "Self-update isn't available for this build."))
                return
            self.root.after(0, lambda: self._finish_update(staged))

        threading.Thread(target=work, daemon=True).start()

    def _update_failed(self, msg: str):
        self._close_update_dialog()
        messagebox.showerror("Update failed", f"{msg}\n\nYou can download the latest "
                             "build from the GitHub releases page.")

    def _shutdown(self):
        """Exit the process immediately, skipping interpreter/library teardown.

        A normal Tk teardown runs C++ static destructors (notably PyMuPDF's
        global MuPDF context) while Python is finalizing; that destructor
        flushes buffered MuPDF warnings through a Python callback into a
        half-dead interpreter and segfaults on quit. os._exit sidesteps the
        whole chain. Safe here because the app persists all state during use
        (prefs on generate; .dmps via the editor save-prompt) — nothing
        important runs in atexit/finalizers.
        """
        try:
            self.root.withdraw()  # instant visual close before the hard exit
        except Exception:
            pass
        os._exit(0)

    def _finish_update(self, staged):
        """Settle unsaved work first; only a confirmed quit arms the swap."""
        if self._generating is not None and not messagebox.askyesno(
                "Update now?", "Generation in progress — quit and update anyway?"):
            updater.discard_staged(staged)
            self._close_update_dialog()
            return
        if self.state == "editing" and self.editor and not self.editor.maybe_close():
            updater.discard_staged(staged)
            self._close_update_dialog()
            return  # user cancelled the save prompt — app stays open, nothing queued
        updater.launch_staged(staged)
        self._shutdown()

    def _on_close(self):
        if self._generating is not None:
            if messagebox.askyesno("Quit?", "Generation in progress — quit anyway?"):
                self._shutdown()
            return
        if self.state == "editing" and self.editor and not self.editor.maybe_close():
            return
        self._shutdown()

    def run(self):
        self.root.mainloop()


def main():
    app = App()
    app.run()


if __name__ == "__main__":
    main()
