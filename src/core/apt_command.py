"""Run a service's ``install_command`` when it is an apt install.

Split from orchestrator.py (1,500-line cap). An exact
``apt-get install [-y] names...`` goes through the ONE shared installer
(utils.apt_packages); any other apt shape is refused and SAID, never run raw
and never silently reshaped.
"""
import os
from typing import List, Optional, Tuple

#: The only flags an apt install_command may carry: apt_install always
#: passes -y itself, so anything else would be silently dropped. The
#: structural guard (tests/test_apt_install_one_path.py) imports this module.
APT_ROUTABLE_FLAGS = ('-y',)
_APT_BINARIES = ('apt', 'apt-get', 'aptitude')


def is_apt_install_command(cmd: List[str]) -> bool:
    """Any apt-family install, whatever its prefix (sudo, env, a full path)."""
    return 'install' in cmd and any(os.path.basename(t) in _APT_BINARIES for t in cmd)


def routable_apt_packages(cmd: List[str]) -> Optional[List[str]]:
    """Package names of an exact ``apt-get install [-y] names…`` command, else None."""
    if len(cmd) < 3 or cmd[0] != 'apt-get' or cmd[1] != 'install':
        return None
    from utils.apt_packages import _PACKAGE_RE  # ONE package-name rule
    names = [t for t in cmd[2:] if t not in APT_ROUTABLE_FLAGS]
    if not names or any(not _PACKAGE_RE.match(t) or '..' in t for t in names):
        return None
    return names


def run_apt_install_command(cmd: List[str]) -> Tuple[bool, str]:
    """(ok, apt's output or the reason it was refused)."""
    from utils.apt_packages import apt_install
    packages = routable_apt_packages(cmd)
    if packages is None:
        return False, (f"unsupported install_command {cmd} — use 'apt-get', "
                       f"'install', {', '.join(map(repr, APT_ROUTABLE_FLAGS))}, <names>")
    return apt_install(*packages)
