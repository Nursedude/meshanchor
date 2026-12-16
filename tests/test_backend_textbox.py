"""DialogBackend.textbox — a scrollable, read-only pane (port of MeshForge's).

The TUI's ``msgbox`` cannot scroll: text taller than the box is clipped at
the bottom (operator on meshanchor-server 2026-12-15, View Logs: "nothing
to scroll"). ``textbox`` is MeshForge's answer (whiptail/dialog
``--scrolltext --textbox <file>``), hardened there over Fable r5/r6:
the box never taller than the tty (a too-tall box is drawn centred and its
first lines are unreachable), never wider than the tty (``_fit_width``),
a 0x0 tty treated as "size unknown", the temp file written as UTF-8 under
any locale, and an empty pane shown as "(no output)".

The MeshForge pins (tests/test_logs_in_app.py, tests/test_compute_handler.py
f4/f5) are carried over here against MeshAnchor's backend.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
for p in (str(SRC / "launcher_tui"), str(SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _backend():
    from backend import DialogBackend
    b = DialogBackend.__new__(DialogBackend)
    b.width, b.height = 78, 20
    return b


def _backend_argv(monkeypatch, cols, lines, text="x", rc=0):
    b = _backend()
    monkeypatch.setattr("os.get_terminal_size",
                        lambda *a: os.terminal_size((cols, lines)))
    seen = {}

    def _run(args, *a, **k):
        seen["args"] = args
        seen["file"] = Path(args[args.index("--textbox") + 1]).read_bytes()
        seen["path"] = args[args.index("--textbox") + 1]
        return rc, ""
    b._run = _run
    b.textbox("T", text)
    return b, seen


def test_textbox_writes_text_and_shows_a_scrolling_textbox(monkeypatch):
    _, seen = _backend_argv(monkeypatch, 80, 24, text="line1\nline2")
    assert "--textbox" in seen["args"]
    assert "--scrolltext" in seen["args"]
    assert seen["file"] == b"line1\nline2"


def test_textbox_removes_its_temp_file(monkeypatch):
    _, seen = _backend_argv(monkeypatch, 80, 24)
    assert not os.path.exists(seen["path"])


def test_textbox_empty_shows_placeholder(monkeypatch):
    _, seen = _backend_argv(monkeypatch, 80, 24, text="")
    assert seen["file"] == b"(no output)"  # blank never reads as clean


@pytest.mark.parametrize("cols,lines", [(80, 24), (60, 24), (50, 12), (48, 15)])
def test_textbox_draws_the_width_it_reports_and_fits_the_height(
        monkeypatch, cols, lines):
    b, seen = _backend_argv(monkeypatch, cols, lines)
    h, w = int(seen["args"][-2]), int(seen["args"][-1])
    assert w - b.TEXTBOX_FRAME_COLS == b.textbox_text_columns()
    assert h <= lines - 2, seen["args"]
    assert w <= cols - 2 or w == 40


def test_fit_width_floor_and_unknown_size(monkeypatch):
    from backend import DialogBackend
    monkeypatch.setattr("os.get_terminal_size",
                        lambda *a: os.terminal_size((30, 24)))
    assert DialogBackend._fit_width(78) == 40          # floor
    monkeypatch.setattr("os.get_terminal_size",
                        lambda *a: os.terminal_size((0, 0)))
    assert DialogBackend._fit_width(78) == 78          # 0x0 = unknown

    def _raise(*a):
        raise OSError("not a tty")
    monkeypatch.setattr("os.get_terminal_size", _raise)
    assert DialogBackend._fit_width(78) == 78


def test_zero_by_zero_tty_keeps_the_default_height(monkeypatch):
    _, seen = _backend_argv(monkeypatch, 0, 0)
    assert int(seen["args"][-2]) == 22


def test_textbox_that_cannot_be_shown_leaves_a_witness(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    _backend_argv(monkeypatch, 80, 24, text="abc", rc=1)
    assert any("could not be displayed" in r.message for r in caplog.records)


def test_textbox_writes_utf8_under_a_legacy_locale(tmp_path):
    """LC_ALL=C + PYTHONUTF8=0: a locale-codec write raised on an em dash."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n"
        f"sys.path[:0] = [{str(SRC)!r}, {str(SRC / 'launcher_tui')!r}]\n"
        "from pathlib import Path\n"
        "from backend import DialogBackend\n"
        "b = DialogBackend.__new__(DialogBackend)\n"
        "b.width, b.height = 78, 20\n"
        "got = {}\n"
        "def _run(args, *a, **k):\n"
        "    got['b'] = Path(args[args.index('--textbox') + 1]).read_bytes()\n"
        "    return 0, ''\n"
        "b._run = _run\n"
        "b.textbox('T', 'UNKNOWN \\u2014 x \\u00b7 y')\n"
        "sys.stdout.buffer.write(got['b'])\n")
    env = dict(os.environ, LC_ALL="C", LANG="C", PYTHONUTF8="0",
               PYTHONCOERCECLOCALE="0")
    r = subprocess.run([sys.executable, str(probe)], capture_output=True,
                       timeout=60, env=env)
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    assert r.stdout == "UNKNOWN — x · y".encode("utf-8")


def test_esc_close_is_not_a_display_failure(monkeypatch, caplog):
    """255 = Esc, now a normal way out of a --scrolltext pane."""
    import logging
    caplog.set_level(logging.WARNING)
    _backend_argv(monkeypatch, 80, 24, text="abc", rc=255)
    assert not any("could not be displayed" in r.message
                   for r in caplog.records)


def test_textbox_passes_its_title(monkeypatch):
    _, seen = _backend_argv(monkeypatch, 80, 24)
    i = seen["args"].index("--title")
    assert seen["args"][i + 1] == "T"
