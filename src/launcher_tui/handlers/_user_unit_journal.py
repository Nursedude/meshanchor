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
"""

import os
import subprocess
from typing import List, Sequence

# Dialog body cap: the tail of the output, so the newest lines are kept.
_BODY_MAX = 3500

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
        "-n", str(lines), "--no-pager",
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
        out = (proc.stdout or "") + (proc.stderr or "")
    except (subprocess.SubprocessError, OSError) as e:
        handler.ctx.dialog.msgbox(
            "Logs unavailable",
            f"Could not read journal: {e}",
        )
        return
    banner = journal_banner(argv, proc.stderr or "")
    if banner:
        banner += "\n"  # one blank line between the warning and the log
    room = _BODY_MAX - len(banner)
    tail = out[-room:] if len(out) > room else (out or "(no output)")
    handler.ctx.dialog.msgbox(title, banner + tail)
