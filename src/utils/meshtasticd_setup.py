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
from typing import Optional, Tuple

from utils.service_check import _sudo_cmd, _sudo_write

logger = logging.getLogger(__name__)

#: Longer than the package unit's RestartSec=3. How long a daemon without a
#: radio takes to give up is NOT measured: the dialog names the seconds.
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


def _run(argv, privileged: bool = True) -> Tuple[bool, str]:
    try:
        r = subprocess.run(_sudo_cmd(argv) if privileged else argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{' '.join(argv)}: {e}"
    return r.returncode == 0, (r.stderr or r.stdout or '').strip()


def _settings(unit_text: str):
    """(key, value) pairs as systemd reads them: spaces around = are ignored."""
    for ln in unit_text.splitlines():
        ln = ln.strip()
        if '=' in ln and not ln.startswith(('#', ';')):
            key, value = ln.split('=', 1)
            yield key.strip(), value.strip()


def is_placeholder(unit_text: str) -> bool:
    """True when the unit's only command is the installer's /bin/echo."""
    starts = [v for k, v in _settings(unit_text) if k == 'ExecStart']
    return bool(starts) and all(v.startswith('/bin/echo') for v in starts)


#: Drop-in settings that say when or how hard to run, never what runs or as
#: whom. Anything else is somebody's choice of service. An allowlist: a key
#: nobody thought of must protect the unit, not expose it.
_HARMLESS_KEYS = frozenset({
    'After', 'Wants', 'ExecStartPre', 'TimeoutStartSec', 'TimeoutStopSec',
    'Restart', 'RestartSec', 'StartLimitBurst', 'StartLimitIntervalSec',
    'MemoryMax', 'LogFilterPatterns', 'Description', 'Documentation',
})


def _dropin_is_a_choice() -> bool:
    folder = LOCAL_UNIT.with_name(LOCAL_UNIT.name + '.d')
    return any(key not in _HARMLESS_KEYS
               for conf in sorted(folder.glob('*.conf'))
               for key, _ in _settings(conf.read_text()))


def settle_unit() -> Tuple[bool, str]:
    """Leave exactly one usable meshtasticd unit; never write one."""
    if LOCAL_UNIT.is_symlink() and str(LOCAL_UNIT.readlink()) == '/dev/null':
        return False, "the meshtasticd service is masked (switched off on purpose)"
    if not (LOCAL_UNIT.exists() or LOCAL_UNIT.is_symlink()):
        if package_unit_present():
            # Also finishes a repair whose reload failed: systemd would still
            # run the placeholder it holds in memory.
            ok, out = _run(['systemctl', 'daemon-reload'])
            if not ok:
                return False, f"systemctl daemon-reload failed: {out or 'no reason given'}"
            return True, "using the package's own service"
        return False, "the meshtasticd package installed no service file"
    try:
        chosen = not is_placeholder(LOCAL_UNIT.read_text()) or _dropin_is_a_choice()
    except (OSError, UnicodeDecodeError) as e:
        return False, f"the existing service files could not be read: {e}"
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
    was_enabled = _run(['systemctl', 'is-enabled', 'meshtasticd'], privileged=False)[0]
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
    try:
        if not (path.exists() or path.is_symlink()):
            return True, ""
    except OSError:
        pass  # a closed directory: rm -f below decides, with privilege
    ok, out = _run(['rm', '-f', str(path)])
    return ok, "removed usb-serial.yaml" if ok else f"{path} was not removed: {out}"


def _main_pid() -> Optional[int]:
    """The daemon's PID, 0 when nothing runs, None when it cannot be read."""
    ok, out = _run(['systemctl', 'show', '-p', 'MainPID', '--value', 'meshtasticd'],
                   privileged=False)
    return int(out) if ok and out.isdigit() else None


def stays_running(wait_s: float = SETTLE_S) -> Optional[bool]:
    """True when the same process is there before and after a wait; None when
    that could not be observed.

    A started unit proves nothing: a daemon that finds no radio exits, and
    systemd keeps starting it again.
    """
    before = _main_pid()
    if not before:
        return None if before is None else False
    time.sleep(wait_s)
    after = _main_pid()
    return None if after is None else after == before
