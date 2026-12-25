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
from pathlib import Path
from typing import Tuple

from utils.service_check import _sudo_cmd, _sudo_write

logger = logging.getLogger(__name__)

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


def settle_unit() -> Tuple[bool, str]:
    """Leave exactly one usable meshtasticd unit; never write one."""
    if not (LOCAL_UNIT.exists() or LOCAL_UNIT.is_symlink()):
        if package_unit_present():
            return True, "using the package's own service"
        return False, "the meshtasticd package installed no service file"
    try:
        text = LOCAL_UNIT.read_text()
    except (OSError, UnicodeDecodeError) as e:
        return False, f"{LOCAL_UNIT} could not be read: {e}"
    if not is_placeholder(text):
        return True, f"kept the existing service file {LOCAL_UNIT}"
    if not package_unit_present():
        return False, (f"{LOCAL_UNIT} is only a placeholder and the package "
                       "installed no service file")
    # reenable, not enable: enable leaves the boot link pointing at the file
    # removed here (measured with systemctl --root, 2026-12-25).
    for argv in (['rm', '-f', str(LOCAL_UNIT)],
                 ['systemctl', 'daemon-reload'],
                 ['systemctl', 'reenable', 'meshtasticd']):
        ok, out = _run(argv)
        if not ok:
            return False, f"{' '.join(argv)} failed: {out or 'no reason given'}"
    logger.info("Removed the placeholder meshtasticd unit; the package's unit applies")
    return True, "replaced the placeholder with the package's own service"
