"""Skip a layout check when this display won't give the window the size it needs.

CI runners have small virtual screens, and the OS shrinks a window that
doesn't fit, so a layout assertion at that size would test the screen, not the
app. Tk's own size limits don't match the real screen on macOS, so this asks
for the size and measures what the window actually got. Call it inside the
test's try/finally (or a fixture that destroys the root) so a skip leaves no
window open."""

import pytest


def skip_unless_window_fits(root, width: int, height: int, *,
                            min_height: int | None = None) -> None:
    """min_height: the shortest window the test's assertions still hold in,
    when the requested height is just a comfortable default."""
    root.geometry(f"{width}x{height}")
    root.update()
    got_w, got_h = root.winfo_width(), root.winfo_height()
    if got_w < width or got_h < (min_height or height):
        pytest.skip(f"needs a {width}x{height} window; this screen gave {got_w}x{got_h}")
