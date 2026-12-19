"""The TUI's user-unit "View Logs" screens read a journal that is still written.

Since the 2026-12-09 RAM-journal roll (``96-meshforge-journal-volatile.conf``,
``Storage=volatile``) journald writes nothing new to the per-user journal
files under ``/var/log/journal``. ``journalctl --user -u <unit>`` reads only
those files, so on meshanchor-server it showed the chat pane's log stuck at its
last pre-roll line (12-03) — with no hint that it was old — while
``journalctl --user-unit=<unit>`` (system journal, filtered to the caller's
uid) showed today's starts. Measured 2026-12-15 on meshanchor-server, lab,
moc5 and kiai (every RAM-journal box), current on moc3 (persistent).

These tests pin:
  * each of the three viewers (chat pane, MeshChatX, NomadNet) runs
    ``journalctl --user-unit=<unit>``, through ONE helper;
  * the sudo -> real-user hop is kept (``--user-unit`` filters on the
    CALLER's uid: run as root it would read root's empty slice);
  * nothing under src/, scripts/ or templates/ still tells an operator to
    run the stale ``journalctl --user -u`` form.
"""

import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
LAUNCHER_TUI = SRC / "launcher_tui"
for p in (str(LAUNCHER_TUI), str(SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _chat_pane():
    from handlers.chat_pane import ChatPaneHandler
    h = ChatPaneHandler.__new__(ChatPaneHandler)
    h.ctx = MagicMock()
    return h, h._view_logs, "meshcore-chat"


def _meshchatx():
    from handlers.meshchatx import MeshChatXHandler
    h = MeshChatXHandler.__new__(MeshChatXHandler)
    h.ctx = MagicMock()
    return h, h._view_logs, "meshchatx"


def _nomadnet():
    from handlers._nomadnet_tmux_service_ops import NomadNetTmuxServiceOpsMixin

    class _H(NomadNetTmuxServiceOpsMixin):
        pass

    h = _H()
    h.ctx = MagicMock()
    return h, h._view_nomadnet_tmux_logs, "nomadnet"


VIEWERS = [
    pytest.param(_chat_pane, id="chat_pane"),
    pytest.param(_meshchatx, id="meshchatx"),
    pytest.param(_nomadnet, id="nomadnet"),
]


def _run_viewer(build, monkeypatch, sudo_user=None):
    if sudo_user is None:
        monkeypatch.delenv("SUDO_USER", raising=False)
    else:
        monkeypatch.setenv("SUDO_USER", sudo_user)
    h, view, unit = build()
    proc = MagicMock(returncode=0, stdout="line\n", stderr="")
    with patch("subprocess.run", return_value=proc) as run:
        view()
    assert run.call_count == 1, "the viewer must run exactly one command"
    argv = run.call_args.args[0]
    return h, argv, unit


@pytest.mark.parametrize("build", VIEWERS)
def test_viewer_reads_user_unit_from_system_journal(build, monkeypatch):
    h, argv, unit = _run_viewer(build, monkeypatch)
    assert argv[0] == "journalctl"
    assert f"--user-unit={unit}" in argv
    # the stale form: '--user' then '-u <unit>' reads the frozen files
    assert "--user" not in argv
    assert "-u" not in argv
    assert "--no-pager" in argv
    h.ctx.dialog.textbox.assert_called_once()


@pytest.mark.parametrize("build", VIEWERS)
def test_viewer_keeps_the_sudo_hop_to_the_real_user(build, monkeypatch):
    me = pwd.getpwuid(os.getuid()).pw_name
    _, argv, unit = _run_viewer(build, monkeypatch, sudo_user=me)
    assert argv[:3] == ["sudo", "-u", me]
    j = argv.index("journalctl")
    assert argv[j + 1] == f"--user-unit={unit}"
    assert "systemctl" not in argv


# The exit-0 shape journalctl really produces for an account outside
# adm/systemd-journal on a Storage=volatile box (measured on
# meshanchor-server 2026-12-15 by the non-author reviewer: rc 0, 22 stale
# lines, newest 12-03, this hint on stderr).
_STALE_STDOUT = "Dec 03 23:31:08 meshanchor-server systemd[862]: Started x.\n"
_NOT_SEEING_HINT = (
    "Hint: You are currently not seeing messages from the system.\n"
    "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
)


@pytest.mark.parametrize("build", VIEWERS)
def test_unreadable_system_journal_puts_a_warning_on_top(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout=_STALE_STDOUT * 400,
                     stderr=_NOT_SEEING_HINT)
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert body.startswith("!! This account cannot read the system journal")
    assert "adm" in body.splitlines()[2]
    assert "Users in groups 'adm'" in body  # journalctl's own hint survives
    assert len(body) <= BODY_MAX


@pytest.mark.parametrize("build", VIEWERS)
def test_no_journal_opened_at_all_still_warns(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    hint = "No journal files were opened due to insufficient permissions."
    proc = MagicMock(returncode=1, stdout="", stderr=hint)
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert body.startswith("!! This account cannot read the system journal")
    assert hint in body


@pytest.mark.parametrize("build", VIEWERS)
def test_readable_journal_gets_no_banner(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout="Dec 15 14:28:39 today\n", stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert not body.startswith("!!")
    assert body == (
        "newest first - newest entry Dec 15 14:28:39\n\n"
        "Dec 15 14:28:39 today\n"
    )


# The TUI msgbox (whiptail --msgbox) could not scroll: text taller than the
# box is CLIPPED at the bottom (operator 2026-12-15 on meshanchor-server:
# "nothing to scroll" — the box showed 12-03 lines and today's sat below
# the fold). So the newest lines must come FIRST, and truncation must drop
# the OLDEST.
_NEWEST_FIRST = (
    "Dec 15 14:28:39 meshanchor-server systemd[857]: Started x.\n"
    "Dec 15 09:27:42 meshanchor-server systemd[857]: Started x.\n"
    "-- Boot 345a8f5 --\n"
    "Dec 03 23:31:08 meshanchor-server systemd[862]: Started x.\n"
)


@pytest.mark.parametrize("build", VIEWERS)
def test_viewer_asks_journalctl_for_newest_first(build, monkeypatch):
    _, argv, _ = _run_viewer(build, monkeypatch)
    assert "-r" in argv[argv.index("journalctl"):]


@pytest.mark.parametrize("build", VIEWERS)
def test_top_of_the_box_is_today(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout=_NEWEST_FIRST, stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    lines = h.ctx.dialog.textbox.call_args.args[1].splitlines()
    assert lines[0] == "newest first - newest entry Dec 15 14:28:39"
    assert lines[2].startswith("Dec 15 14:28:39")


@pytest.mark.parametrize("build", VIEWERS)
def test_truncation_drops_the_oldest_lines(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    old = "Dec 03 23:31:08 meshanchor-server systemd[862]: Started x.\n"
    proc = MagicMock(returncode=0, stdout=_NEWEST_FIRST + old * 400, stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert len(body) <= BODY_MAX
    assert "Dec 15 14:28:39" in body.splitlines()[2]


@pytest.mark.parametrize("build", VIEWERS)
def test_no_entries_says_so_in_the_header(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout="-- No entries --\n", stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    assert h.ctx.dialog.textbox.call_args.args[1].splitlines()[0] == (
        "newest first - no entries")


@pytest.mark.parametrize("build", VIEWERS)
def test_root_without_a_real_user_says_whose_slice_it_is(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout="-- No entries --\n", stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert body.startswith("!! Running as root with no real user")
    assert "-- No entries --" in body


@pytest.mark.parametrize("build", VIEWERS)
def test_root_dropping_to_the_real_user_gets_no_root_banner(build, monkeypatch):
    me = pwd.getpwuid(os.getuid()).pw_name
    monkeypatch.setenv("SUDO_USER", me)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout="Dec 15 line\n", stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    assert not h.ctx.dialog.textbox.call_args.args[1].startswith("!!")


@pytest.mark.skipif(shutil.which("journalctl") is None,
                    reason="no journalctl on this host")
def test_real_journalctl_accepts_the_argv():
    """The flag spelling must parse on a real journalctl (not only in a mock)."""
    from handlers._user_unit_journal import user_unit_journal_argv
    argv = user_unit_journal_argv(["systemctl", "--user"],
                                  "zz-meshanchor-no-such-unit", lines=1)
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert "unrecognized option" not in proc.stderr


# Stale forms. Line rule: `journalctl` then, later on the line, a bare
# `--user` (not `--user-unit`) preceded by whitespace — catches
# `--user -u x`, `-u x --user`, `--user --unit=x`, `-q --user -fu x` ...
# List rule (whole file, spans newlines): a "journalctl" literal followed,
# within the same list, by a "--user" element.
# The line rule's command ends where systemctl/loginctl begin: a one-line JSON
# rule annotation reads "journalctl --user-unit=x -n 50; systemctl --user
# status x", and that bare `--user` is systemctl's (MeshForge port,
# 2026-12-18; a separator class `[;|&]` missed `-g 'a|b' --user -u x`).
_STALE_LINE = re.compile(
    r"journalctl\b(?:(?!systemctl|loginctl)[^\n])*?\s--user(?![-\w])")
_STALE_LIST = re.compile(
    r"[\"']journalctl[\"']"
    r"(?:\s*,\s*(?:f?[\"'][^\"'\n]*[\"']|[\w.]+))*?"
    r"\s*,\s*[\"']--user[\"']"
)


def _stale_hits(text):
    hits = [n for n, line in enumerate(text.splitlines(), 1)
            if _STALE_LINE.search(line)]
    hits += [text.count("\n", 0, m.start()) + 1
             for m in _STALE_LIST.finditer(text)]
    return sorted(set(hits))


def test_no_stale_user_journal_command_left_in_tree():
    hits = []
    # configs/ (mini rule annotations) and .claude/skills carry operator- and
    # session-facing hints too — MeshForge's 4 stale annotations hid in
    # exactly the tree this guard did not scan (2026-12-18).
    for top in ("src", "scripts", "templates", "configs", ".claude/skills"):
        assert (REPO_ROOT / top).is_dir(), f"scanned tree vanished: {top}"
        for path in sorted((REPO_ROOT / top).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            lines = text.splitlines()
            for n in _stale_hits(text):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{n}: "
                            f"{lines[n - 1].strip()}")
    assert not hits, (
        "journalctl's per-user mode reads journal files that a "
        "Storage=volatile box stopped writing — use "
        "`journalctl --user-unit=<unit>`:\n" + "\n".join(hits)
    )


@pytest.mark.parametrize("text", [
    'print("  journalctl --user -u nomadnet -n 50")',
    "argv += ['journalctl', '--user', '-u', 'x']",
    '"journalctl", "--user", "-u", "meshcore-chat",',
    # the seven forms the r1 reviewer planted past the first guard
    'argv += [\n    "journalctl",\n    "--user",\n    "-u",\n    "x",\n]',
    "journalctl -u x --user",
    "journalctl --user --unit=x",
    "journalctl --user -n 50 -u x",
    "journalctl -q --user -u x",
    '["journalctl","--user","--unit","x"]',
    "journalctl --user -fu x",
    '["journalctl", f"-n{n}", "--user", "-u", unit]',
    "Check: journalctl --user -u nomadnet -n 50; systemctl --user status x",
    "systemctl --user status x; journalctl --user -u x",
    "journalctl -g 'err|fail' --user -u x",
    'journalctl --since "1 min ago; now" --user -u x',
    "journalctl -t 'a&b' --user -u x",
])
def test_guard_catches_stale_form(text):
    """The guard above is only evidence if it can fail."""
    assert _stale_hits(text)


@pytest.mark.parametrize("text", [
    "journalctl --user-unit=meshchatx -n 50",
    '"journalctl", "--user-unit=nomadnet",',
    "journalctl's per-user mode (``--user``) there reports",
    '["systemctl", "--user", "restart", "x"]',
    "journalctl -u rnsd\nsystemctl --user status x",
    "Check: journalctl --user-unit=nomadnet -n 50; systemctl --user status x",
    "journalctl -u rnsd | grep x && systemctl --user restart y",
    "journalctl --user-unit=x -n 50 then systemctl --user status x",
])
def test_guard_passes_sound_form(text):
    assert not _stale_hits(text)


# r1 (newest-first) IMPORTANT: a FAILED read must never be headed "no
# entries" (honest_failure_modes #2). Measured shapes: `sudo -u nobody
# journalctl ...` -> rc 1, empty stdout, "No journal files were opened ...";
# a broken sudo hop -> rc 1, empty stdout, "sudo: a password is required".
@pytest.mark.parametrize("build", VIEWERS)
@pytest.mark.parametrize("rc,stderr", [
    (1, "No journal files were opened due to insufficient permissions.\n"),
    (1, "sudo: a password is required\n"),
    (0, ""),  # empty stdout with rc 0 is not "no entries" either
])
def test_failed_or_empty_read_is_never_headed_no_entries(
        build, rc, stderr, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=rc, stdout="", stderr=stderr)
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert "no entries" not in body
    header = [l for l in body.splitlines() if l.startswith("newest first")][0]
    assert header == f"newest first - read failed (journalctl exit {rc}, no log lines)"


@pytest.mark.parametrize("build", VIEWERS)
def test_a_line_that_is_not_a_timestamp_is_not_named_newest(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout="mié 15 14:28:39 box x: y\n", stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    first = h.ctx.dialog.textbox.call_args.args[1].splitlines()[0]
    assert first == "newest first - newest entry time not recognised"


@pytest.mark.parametrize("build", VIEWERS)
def test_huge_stderr_cannot_push_the_body_past_the_cap(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    proc = MagicMock(returncode=0, stdout=_NEWEST_FIRST, stderr="e" * 5000)
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert len(body) <= BODY_MAX
    assert "Dec 15 14:28:39" in body  # the newest log line still shows


# The scrollable pane (backend.textbox, ported from MeshForge): View Logs
# shows ALL it read, the operator scrolls; newest-first + header stay so
# the top of the pane is still today.
from handlers._user_unit_journal import BODY_MAX, MSGBOX_BODY_MAX  # noqa: E402


@pytest.mark.parametrize("build", VIEWERS)
def test_logs_go_to_the_scrollable_pane_not_the_msgbox(build, monkeypatch):
    h, _, _ = _run_viewer(build, monkeypatch)
    h.ctx.dialog.textbox.assert_called_once()
    h.ctx.dialog.msgbox.assert_not_called()


@pytest.mark.parametrize("build", VIEWERS)
def test_a_full_100_line_read_is_shown_whole(build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    line = ("Dec 15 14:28:39 meshanchor-server systemd[857]: "
            + "x" * 550 + "\n")   # ~600 chars; real meshchatx lines reach 213
    proc = MagicMock(returncode=0, stdout=line * 100, stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.textbox.call_args.args[1]
    assert body.count("Dec 15 14:28:39 meshanchor-server") == 100


@pytest.mark.parametrize("build", VIEWERS)
def test_a_dialog_without_textbox_falls_back_to_the_capped_msgbox(
        build, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    h, view, _ = build()
    h.ctx.dialog = MagicMock(spec=["msgbox"])
    proc = MagicMock(returncode=0, stdout=_NEWEST_FIRST * 200, stderr="")
    with patch("subprocess.run", return_value=proc):
        view()
    body = h.ctx.dialog.msgbox.call_args.args[1]
    assert len(body) <= MSGBOX_BODY_MAX
    assert body.splitlines()[0] == "newest first - newest entry Dec 15 14:28:39"


# Fable r1 (textbox port) I-1: with --scrolltext whiptail puts focus on the
# text, so Enter does NOT close the pane (measured: only Esc, or Tab then
# Enter). The way out must be on screen.
#
# Fable r2: as a title SUFFIX the hint was truncated away below ~72 columns
# (whiptail cuts a title from the END: at 60x24 "Esc closes" was gone, at
# 48x15 only "PgUp/" was left). So the keys go FIRST and must fit the
# title row of the narrowest box the backend draws (the 40-column floor;
# measured (r3) title room = box width - 6; the pin uses -7, one safe).
_FLOOR_TITLE_CHARS = 40 - 7


@pytest.mark.parametrize("build", VIEWERS)
def test_the_pane_title_says_how_to_scroll_and_close(build, monkeypatch):
    from handlers._user_unit_journal import TEXTBOX_KEYS_PREFIX
    h, _, _ = _run_viewer(build, monkeypatch)
    title = h.ctx.dialog.textbox.call_args.args[0]
    assert title.startswith(TEXTBOX_KEYS_PREFIX)
    visible = title[:_FLOOR_TITLE_CHARS]
    assert "Esc closes" in visible
    assert "PgDn" in visible


def test_a_log_that_fits_whole_is_never_cut():
    """r2 N-1: the marker reserve cut a log whose total fit the cap."""
    from handlers._user_unit_journal import format_journal_body
    line = "Dec 15 14:28:39 box x: " + "y" * 6 + "\n"   # 30 chars < the marker
    stdout = line * 100
    top_len = len("newest first - newest entry Dec 15 14:28:39\n\n")
    exact = top_len + len(stdout)
    for cap in (exact, exact + 20):
        body = format_journal_body(["journalctl"], stdout, "", 0, body_max=cap)
        assert "not shown" not in body
        assert body.count("Dec 15 14:28:39 box") == 100


# Fable r1 (textbox port) I-2: a char cap cut mid-line with no marker, so a
# half line at the bottom read as the oldest entry. Cut on line boundaries
# and say how many older lines were dropped.
@pytest.mark.parametrize("line_len", [170, 250, 600])
def test_a_cut_keeps_whole_lines_and_says_how_many_were_dropped(line_len):
    from handlers._user_unit_journal import format_journal_body
    line = "Dec 15 14:28:39 box x: " + "y" * (line_len - 24) + "\n"
    body = format_journal_body(["journalctl"], line * 100, "", 0,
                               body_max=5000)
    assert len(body) <= 5000
    log_lines = [l for l in body.splitlines() if l.startswith("Dec 15")]
    assert all(len(l) == line_len - 1 for l in log_lines)
    kept = len(log_lines)
    assert kept < 100
    assert body.rstrip("\n").endswith(
        f"({100 - kept} older lines not shown - over the size cap)")


def test_nothing_cut_means_no_marker():
    from handlers._user_unit_journal import format_journal_body
    body = format_journal_body(["journalctl"], _NEWEST_FIRST, "", 0)
    assert "not shown" not in body


# Fable r3: under a non-UTF-8 whiptail (LC_ALL=C, or an LC_ALL/LANG naming an
# ungenerated locale — r4 measured; an empty LANG is coerced to C.UTF-8) whiptail ENDS a title at its first non-ASCII
# char — "Esc closes · PgDn …" rendered as just "Esc closes" (21/21 renders),
# and the r2 suffix form lost its hint the same way. Third round on "the
# way out / what this pane is must be on screen", so the rule is the seam:
# a pane TITLE is ASCII, whole, every viewer.
@pytest.mark.parametrize("build", VIEWERS)
def test_the_pane_title_is_ascii(build, monkeypatch):
    h, _, unit = _run_viewer(build, monkeypatch)
    title = h.ctx.dialog.textbox.call_args.args[0]
    assert title.isascii(), title
    assert "journal" in title  # the pane's name survives too


def test_one_char_over_the_cap_is_cut_with_a_marker():
    """r3 N-1: pin the upper edge of the fits-whole return."""
    from handlers._user_unit_journal import format_journal_body
    line = "Dec 15 14:28:39 box x: " + "y" * 6 + "\n"
    stdout = line * 100
    exact = len("newest first - newest entry Dec 15 14:28:39\n\n") + len(stdout)
    body = format_journal_body(["journalctl"], stdout, "", 0,
                               body_max=exact - 1)
    assert len(body) <= exact - 1
    assert "older lines not shown" in body


# Fable r4: under a non-UTF-8 whiptail a body line holding ANY non-ASCII
# char is CLIPPED at the box edge, not wrapped (measured LC_ALL=C, 40x10:
# "newest first - read failed (journalct" — exit code and "no log lines"
# lost). The text this helper writes itself must therefore be ASCII; given
# ASCII journal input, the whole body is ASCII. (Non-ASCII inside real
# journal lines is the backend-locale slice, not this helper's.)
@pytest.mark.parametrize("stdout,stderr,rc,cap", [
    (_NEWEST_FIRST, "", 0, 64000),
    ("-- No entries --\n", "", 0, 64000),
    ("", "No journal files were opened due to insufficient permissions.\n",
     1, 64000),
    ("", "", 0, 64000),
    ("weird first line\n", "", 0, 64000),
    (_NEWEST_FIRST * 200, "e" * 5000, 0, 3500),          # cut + stderr cut
    (_NEWEST_FIRST, _NOT_SEEING_HINT, 0, 64000),         # banner
])
def test_the_body_this_helper_writes_is_ascii(stdout, stderr, rc, cap,
                                              monkeypatch):
    from handlers._user_unit_journal import format_journal_body
    monkeypatch.setattr(os, "geteuid", lambda: 0)        # root banner too
    body = format_journal_body(["journalctl"], stdout, stderr, rc,
                               body_max=cap)
    bad = sorted({c for c in body if not c.isascii()})
    assert not bad, bad
