"""Exercise real main-loop layout, not just isolated editor construction."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from session import Session, save_session
from riser_scene import layout_riser
from test_riser_workflows import seven_rsp_design

@pytest.mark.gui
def test_full_app_opens_seven_rsp_project_and_switches_to_riser(tmp_path):
    design = seven_rsp_design()
    design.riser_document = layout_riser(design)
    project = save_session(Session(design, path=tmp_path / 'demo.dmps'))
    # A nested update_idletasks() loop prevents even Tk's timeout callback
    # from firing. Bound this regression at the process level and dump the
    # actual Python stack instead of hanging the whole suite. The bound is
    # generous because a real hang never ends, while a slow CI Mac can take
    # well over 8 s just to show its first window.
    script = textwrap.dedent('''
        import faulthandler, os, sys
        from pathlib import Path
        sys.path.insert(0, 'scripts')
        import app
        app.output_dir = lambda: Path(sys.argv[1]).parent
        app.load_prefs = lambda: {}
        app.list_recent_sessions = lambda **kw: []
        app.App._check_for_updates = lambda *a, **kw: None
        faulthandler.dump_traceback_later(60, exit=True)
        application = app.App()
        errors = []
        application.root.report_callback_exception = lambda *args: errors.append(args)
        import time
        settle_deadline = []
        def check_and_exit():
            # Check from inside the event loop and exit directly. root.quit()
            # is not enough: on Windows, CTk runs an update() before entering
            # mainloop, and a quit requested during it is reset when mainloop
            # starts, so the process would wait forever.
            # A slow CI machine can take several seconds to map the riser
            # canvas; keep looking for up to 30 s before judging it.
            if not settle_deadline:
                settle_deadline.append(time.monotonic() + 30)
            if (not application.editor.riser_tab.canvas.winfo_ismapped()
                    and time.monotonic() < settle_deadline[0]):
                application.root.after(250, check_and_exit)
                return
            try:
                assert not errors, errors
                assert application.editor.tabs.get() == 'RISER'
                assert application.editor.riser_tab.canvas.winfo_ismapped()
                assert not application.editor.tabs.tab('RSP/POWER').winfo_ismapped()
                assert not application.editor.tabs.tab('SPLITTERS').winfo_ismapped()
                assert len(application.session.design.rsps) == 7
            except BaseException:
                import traceback
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(1)
            print('PROJECT_OPEN_OK', flush=True)
            os._exit(0)
        def open_project():
            try:
                application._open_session_path(Path(sys.argv[1]))
                application.editor.tabs.set('RISER')
            finally:
                # Let the opened editor lay itself out before checking it.
                application.root.after(1000, check_and_exit)
        application.root.after(0, open_project)
        application.run()
        print('MAINLOOP_RETURNED', flush=True)
        os._exit(1)
    ''')
    result = subprocess.run([sys.executable, '-c', script, str(project)], cwd=ROOT,
                            capture_output=True, text=True, timeout=90)
    if ('_tkinter.TclError' in result.stderr
            and ('no display name' in result.stderr or "couldn't connect to display" in result.stderr)):
        pytest.skip('Tk display unavailable')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PROJECT_OPEN_OK' in result.stdout
