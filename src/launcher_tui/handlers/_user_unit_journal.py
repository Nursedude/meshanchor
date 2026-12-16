"""One reader for the TUI's user-unit "View Logs" screens.

Chat pane, MeshChatX and NomadNet each read their user unit's log through
journalctl's per-user mode (the ``--user`` flag with ``-u <unit>``). That
mode reads only the per-user journal files under ``/var/log/journal``, which
journald stops writing once a box runs ``Storage=volatile`` (the fleet's
RAM-journal drop-in, rolled 2026-12-09). The screens then showed the last
lines written before the roll (12-03 on meshanchor-server: the unit's last
start in the boot that ended 12-09) with no sign they were old.
``journalctl --user-unit=<unit>`` reads the system journal (``/run`` or
``/var``, whichever is live) filtered to the caller's uid, so it is current
on both kinds of box.

``--user-unit`` filters on the CALLER's uid, so the command still goes
through the handler's sudo -> real-user hop (``_user_systemctl_argv``): run
as root it reads root's slice, which is empty for these units.

Two cases still cannot show today's lines, and the dialog says so at the
TOP (a trailing journalctl hint is easy to miss under 100 log lines):

* the account is not in ``adm``/``systemd-journal``: journalctl cannot open
  the system journal, still opens the old per-user files, exits 0 and
  prints stale lines plus a generic hint (measured on meshanchor-server
  2026-12-15: newest line 12-03);
* the TUI runs as root with no real user to drop to (no SUDO_USER).

The log goes to the backend's scrollable ``textbox`` (ported from MeshForge
2026-12-15). It used to go to a ``--msgbox``, which cannot scroll: text
taller than the box is clipped at the bottom (operator on meshanchor-server
2026-12-15: "nothing to scroll" — today's lines sat below the fold under
12-03 ones). The read stays ``-r`` (newest first) with a header naming the
newest entry's time, so the top of the pane is today either way; a dialog
without ``textbox`` falls back to the msgbox with the small cap.
"""

import os
import re
import subprocess
from typing import List, Sequence

# Body caps. The log is newest-first (-r), so a cap cuts the OLDEST lines,
# on whole-line boundaries, and says how many it dropped. The textbox cap
# fits 100 lines of ~600 chars (real meshchatx lines reach 213, Fable r1);
# the msgbox fallback clips at the bottom, so it keeps the old small cap.
BODY_MAX = 64000
MSGBOX_BODY_MAX = 3500

# With --scrolltext whiptail focuses the text: Enter does NOT close the pane
# (measured, Fable r1 — only Esc, or Tab then Enter). Say so in the title,
# FIRST: whiptail truncates a title from the END, and as a suffix the hint
# vanished below ~72 columns (Fable r2: gone at 60x24, a phone SSH width).
# 28 chars — fits the title row of the narrowest (40-column floor) box.
# ASCII ONLY: under a non-UTF-8 locale whiptail ENDS a title at its first
# non-ASCII char ("·" cut it to "Esc closes", Fable r3).
TEXTBOX_KEYS_PREFIX = "Esc closes | PgDn scrolls | "

# journalctl's own words when it could not open the system journal. The
# first is the exit-0 case (it read only the caller's files), the second
# the case where it opened nothing at all.
_NO_SYSTEM_JOURNAL_HINTS = (
    "not seeing messages from",
    "insufficient permissions",
)

NO_SYSTEM_JOURNAL_BANNER = (
    "!! This account cannot read the system journal. Lines below may be OLD\n"
    "!! (written before the RAM-journal roll), not today's. Fix: add the\n"
    "!! user to group adm (sudo usermod -aG adm <user>) and log in again.\n"
)

ROOT_SLICE_BANNER = (
    "!! Running as root with no real user to switch to (SUDO_USER unset):\n"
    "!! this is root's own slice of the journal, not the operator's unit.\n"
    "!! Start the TUI with sudo from the operator's account.\n"
)


def user_unit_journal_argv(
    systemctl_argv: Sequence[str], unit: str, lines: int = 100,
) -> List[str]:
    """Turn a handler's ``systemctl --user`` argv into the journal read.

    ``systemctl_argv`` is ``_user_systemctl_argv([])``: either
    ``['systemctl', '--user']`` or the sudo/env prefix followed by them.
    """
    prefix = [a for a in systemctl_argv if a not in ("systemctl", "--user")]
    return prefix + [
        "journalctl", f"--user-unit={unit}",
        "-n", str(lines), "-r", "--no-pager",
    ]


def journal_banner(argv: Sequence[str], stderr: str) -> str:
    """The warning that must sit above the log, or '' when the read is sound."""
    banner = ""
    if argv and argv[0] == "journalctl" and os.geteuid() == 0:
        banner += ROOT_SLICE_BANNER
    if any(h in (stderr or "") for h in _NO_SYSTEM_JOURNAL_HINTS):
        banner += NO_SYSTEM_JOURNAL_BANNER
    return banner


def show_user_unit_journal(handler, unit: str, title: str) -> None:
    """Run the journal read for ``unit`` and show it in a dialog.

    stderr is shown with stdout, and a read that cannot be current gets a
    banner at the top — never stale lines that pass for today's, never an
    empty box that reads as "nothing logged".
    """
    argv = user_unit_journal_argv(handler._user_systemctl_argv([]), unit)
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=10,
        )
    except (subprocess.SubprocessError, OSError) as e:
        handler.ctx.dialog.msgbox(
            "Logs unavailable",
            f"Could not read journal: {e}",
        )
        return
    textbox = getattr(handler.ctx.dialog, "textbox", None)
    if callable(textbox):   # scrollable: the operator can reach all 100
        textbox(TEXTBOX_KEYS_PREFIX + title, format_journal_body(
            argv, proc.stdout or "", proc.stderr or "", proc.returncode))
        return
    handler.ctx.dialog.msgbox(title, format_journal_body(
        argv, proc.stdout or "", proc.stderr or "", proc.returncode,
        body_max=MSGBOX_BODY_MAX))


# journalctl's default "short" timestamp: "Dec 15 14:28:39". Anything else
# (another locale's month names, a stray line) is never named as a time.
_SHORT_STAMP = re.compile(r"[A-Z][a-z]{2} [ 0-3]\d \d\d:\d\d:\d\d")

# journalctl's own stdout line for a read that worked and matched nothing.
_NO_ENTRIES = "-- No entries --"

# stderr goes above the log; capped so it can never push the log (or the
# whole body) past the dialog cap.
_STDERR_MAX = 600


def _header(stdout: str, returncode: int) -> str:
    """The first line of the box: the order, and what the read found.

    "no entries" only when journalctl SAID so — an empty stdout from a
    failed read (rc != 0, a refused sudo hop) is a failure, never an empty
    log (honest_failure_modes #2).
    """
    for line in stdout.splitlines():
        if not line or line.startswith("--"):
            continue
        m = _SHORT_STAMP.match(line)
        stamp = m.group(0) if m else "time not recognised"
        return "newest first - newest entry " + stamp
    if _NO_ENTRIES in stdout:
        return "newest first - no entries"
    return (f"newest first - read failed (journalctl exit {returncode}, "
            f"no log lines)")


def format_journal_body(argv: Sequence[str], stdout: str, stderr: str,
                        returncode: int = 0,
                        body_max: int = BODY_MAX) -> str:
    """Dialog text: banner, a header saying the order, stderr, then the log.

    The newest entries come first, so the cap cuts the OLDEST — on whole
    lines, with a closing line that says how many were dropped (a half line
    at the bottom must never pass for the oldest entry). journalctl's own
    stderr (hints) goes above the log so the cap never cuts it either.
    """
    banner = journal_banner(argv, stderr)
    top = (banner + "\n" if banner else "") + _header(stdout, returncode) + "\n\n"
    err = stderr.strip()
    if err:
        if len(err) > _STDERR_MAX:
            err = err[:_STDERR_MAX] + " ...(stderr cut)"
        top += err + "\n\n"
    if not stdout:
        return (top + "(no output)")[:body_max]
    room = body_max - len(top)
    if len(stdout) <= room:   # fits whole: never cut, never a marker
        return top + stdout
    lines = stdout.splitlines(keepends=True)
    kept, used = [], 0
    for i, line in enumerate(lines):
        rest = len(lines) - i - 1
        # reserve room for the marker in case a later line will not fit
        marker = (f"({len(lines) - i} older lines not shown - "
                  f"over the size cap)\n")
        need = len(line) + (0 if rest == 0 else len(marker))
        if used + need > room:
            return top + "".join(kept) + marker if used + len(marker) <= room \
                else (top + "".join(kept))[:body_max]
        kept.append(line)
        used += len(line)
    return top + "".join(kept)
