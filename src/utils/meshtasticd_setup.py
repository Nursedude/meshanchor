"""After ``apt install meshtasticd``: use what the Debian package ships.

The package brings its own config.yaml, available.d/ and a systemd unit that
runs the daemon as the ``meshtasticd`` user. This module only fills what is
missing; it never replaces a config or a unit somebody chose:

  * a hand-made or older MeshAnchor unit in /etc keeps running as it is. Its
    node identity lives in root's home; swapping the unit would start the box
    as a NEW node.
  * the "No radio detected" placeholder an old install wrote (it only echoes)
    is removed, because it hides the package's real unit.
"""
import logging
import subprocess
import time
from pathlib import Path
from typing import Tuple

from utils.service_check import _sudo_cmd, _sudo_write

logger = logging.getLogger(__name__)

#: Longer than the package unit's RestartSec=3 plus a failed radio search.
SETTLE_S = 6.0

MAIN_CONFIG = Path('/etc/meshtasticd/config.yaml')
CONFIG_TEMPLATE = Path(__file__).resolve().parents[2] / 'templates' / 'config.yaml'
LOCAL_UNIT = Path('/etc/systemd/system/meshtasticd.service')
PACKAGE_UNITS = (Path('/usr/lib/systemd/system/meshtasticd.service'),
                 Path('/lib/systemd/system/meshtasticd.service'))


def ensure_main_config() -> Tuple[bool, str]:
    """Write config.yaml only when it is missing or empty."""
    try:
        if MAIN_CONFIG.exists() and MAIN_CONFIG.read_text().strip():
            return True, "config.yaml kept as it is"
        content = CONFIG_TEMPLATE.read_text()
    except (OSError, UnicodeDecodeError) as e:
        return False, f"config.yaml could not be checked: {e}"
    if not MAIN_CONFIG.parent.is_dir():
        return False, f"{MAIN_CONFIG.parent} does not exist: meshtasticd is not installed"
    return _sudo_write(str(MAIN_CONFIG), content)


def package_unit_present() -> bool:
    return any(p.is_file() for p in PACKAGE_UNITS)


def _run(argv) -> Tuple[bool, str]:
    try:
        r = subprocess.run(_sudo_cmd(argv), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{' '.join(argv)}: {e}"
    return r.returncode == 0, (r.stderr or r.stdout or '').strip()


def is_placeholder(unit_text: str) -> bool:
    """True when the unit's only command is the installer's /bin/echo."""
    starts = [ln.split('=', 1)[1].strip() for ln in unit_text.splitlines()
              if ln.strip().startswith('ExecStart=')]
    return bool(starts) and all(s.startswith('/bin/echo') for s in starts)


def _dropin_picks_command() -> bool:
    """An operator's drop-in that names the command or the user is a choice."""
    folder = LOCAL_UNIT.with_name(LOCAL_UNIT.name + '.d')
    return any(ln.strip().startswith(('ExecStart=', 'User='))
               for conf in sorted(folder.glob('*.conf'))
               for ln in conf.read_text().splitlines())


def settle_unit() -> Tuple[bool, str]:
    """Leave exactly one usable meshtasticd unit; never write one."""
    if LOCAL_UNIT.is_symlink() and str(LOCAL_UNIT.readlink()) == '/dev/null':
        return False, "the meshtasticd service is masked (switched off on purpose)"
    if not (LOCAL_UNIT.exists() or LOCAL_UNIT.is_symlink()):
        if package_unit_present():
            return True, "using the package's own service"
        return False, "the meshtasticd package installed no service file"
    try:
        chosen = not is_placeholder(LOCAL_UNIT.read_text()) or _dropin_picks_command()
    except (OSError, UnicodeDecodeError) as e:
        return False, f"{LOCAL_UNIT} could not be read: {e}"
    if chosen:
        return True, f"kept the existing service file {LOCAL_UNIT}"
    if not package_unit_present():
        return False, (f"{LOCAL_UNIT} is only a placeholder and the package "
                       "installed no service file")
    # Stop first: the placeholder stays "active (exited)", and a later start
    # then returns 0 without starting anything (drilled 2026-12-25).
    # reenable, not enable: enable leaves the boot link pointing at the file
    # removed here. Only when it was enabled: this repair must not change
    # whether the service starts at boot.
    was_enabled = _run(['systemctl', 'is-enabled', 'meshtasticd'])[0]
    steps = [['systemctl', 'stop', 'meshtasticd'],
             ['rm', '-f', str(LOCAL_UNIT)],
             ['systemctl', 'daemon-reload']]
    if was_enabled:
        steps.append(['systemctl', 'reenable', 'meshtasticd'])
    for argv in steps:
        ok, out = _run(argv)
        if not ok:
            return False, f"{' '.join(argv)} failed: {out or 'no reason given'}"
    logger.info("Removed the placeholder meshtasticd unit; the package's unit applies")
    return True, "replaced the placeholder with the package's own service"


def remove_usb_config() -> Tuple[bool, str]:
    """Remove config.d/usb-serial.yaml. The package gives /etc/meshtasticd to
    its own user, so a plain unlink fails for a normal operator."""
    path = MAIN_CONFIG.parent / 'config.d' / 'usb-serial.yaml'
    if not (path.exists() or path.is_symlink()):
        return True, ""
    ok, out = _run(['rm', '-f', str(path)])
    return ok, "removed usb-serial.yaml" if ok else f"{path} was not removed: {out}"


def _main_pid() -> str:
    ok, out = _run(['systemctl', 'show', '-p', 'MainPID', '--value', 'meshtasticd'])
    return out if ok and out.isdigit() and out != '0' else ''


def stays_running(wait_s: float = SETTLE_S) -> bool:
    """True when one and the same process is there before and after a wait.

    A started unit proves nothing: a daemon that finds no radio exits, and
    systemd keeps starting it again.
    """
    before = _main_pid()
    if not before:
        return False
    time.sleep(wait_s)
    return _main_pid() == before
