"""SECURITY.md "Known gaps" must name what an INSTALLED box can still carry.

SEC-3/A twin (MeshForge 414fd292, 2026-12-04): new installs write radio udev
rules 0660 + GROUP, but the installer never rewrites an existing file and
99-meshcore.rules is copied by hand — an upgraded box keeps 0666. The row must
say so with the operator's check and fix, never read as "fixed" on a box that
still carries the old rule.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def _known_gaps() -> str:
    text = (_ROOT / "SECURITY.md").read_text()
    m = re.search(r"^### Known gaps.*?(?=^#{2,3} )", text, re.M | re.S)
    assert m, "SECURITY.md has no 'Known gaps' section"
    return m.group(0)


def test_udev_gap_names_both_files_the_check_and_the_fix():
    row = next(l for l in _known_gaps().splitlines() if "99-meshtastic.rules" in l)
    for needle in ('MODE="0660"', "never rewrites an existing file",
                   "99-meshcore.rules", "grep 0666 /etc/udev/rules.d/99-meshtastic.rules",
                   "id <user>", "getent group spi", "udevadm control --reload-rules",
                   "udevadm trigger", "MeshCore-only install", "Re-run the `grep 0666` check"):
        assert needle in row, f"udev known-gap row no longer says {needle!r}"


def test_broker_gap_names_the_listener_the_persistence_duplicate_and_the_owner():
    """SEC-3/B twin (MF 7ee1201c + 5e9567f0; port review r1 #1/#6): an
    installed pre-SEC-3/B meshanchor.conf listens everywhere, duplicates the
    stock persistence_location (mosquitto will not start) and its secret files
    are root-owned. The row says all three, the check, both fixes, and that
    the re-install rewrites the password file to one account."""
    row = next(l for l in _known_gaps().splitlines() if "meshanchor.conf" in l)
    for needle in ("listener <port> localhost", "LAN listener", "refused",
                   "persistence_location", "Duplicate persistence_location",
                   "chown mosquitto:mosquitto", "chmod 0600",
                   "ONLY the profile's user", "Install Mosquitto Config"):
        assert needle in row, f"broker known-gap row no longer says {needle!r}"


def test_broker_gap_names_what_the_code_actually_writes():
    """The row quotes the generated listener shape — pin it to the code so the
    two cannot drift (hfm #5)."""
    import sys
    sys.path.insert(0, str(_ROOT / "src"))
    from utils.broker_profiles import create_private_profile, generate_mosquitto_conf
    conf = generate_mosquitto_conf(create_private_profile(password="pw"))
    assert "listener 1883 localhost" in conf
    assert "bind_address" not in [l.split()[0] for l in conf.splitlines()
                                  if l.strip() and not l.lstrip().startswith("#")]


def test_udev_gap_fix_commands_actually_fix_an_old_file(tmp_path):
    """The row's two sed fixes, run on copies of the PRE-SEC-3/A files, must
    leave no world-open mode and the meshcore lines with a group (a fix that
    drops the GROUP leaves the node root-only; one that keeps 0666 fixes
    nothing). Behaviour, not text."""
    row = next(l for l in _known_gaps().splitlines() if "99-meshtastic.rules" in l)
    seds = re.findall(r"`sudo sed -i '([^']+)' (/etc/udev/rules\.d/[\w.-]+)`", row)
    assert {Path(p).name for _, p in seds} == {"99-meshtastic.rules", "99-meshcore.rules"}, seds
    old = {
        "99-meshtastic.rules": 'SUBSYSTEM=="spidev", MODE="0666", GROUP="spi"\n'
                               'SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", MODE="0666", GROUP="dialout"\n',
        "99-meshcore.rules": 'SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{serial}=="X1", '
                             'SYMLINK+="ttyMeshCore", MODE="0666"\n',
    }
    for expr, path in seds:
        f = tmp_path / Path(path).name
        f.write_text(old[f.name])
        subprocess.run(["sed", "-i", expr, str(f)], check=True, timeout=10)
        out = f.read_text()
        assert "0666" not in out, (f.name, out)
        for line in out.splitlines():
            assert 'MODE="0660"' in line and "GROUP=" in line, (f.name, line)
    assert 'ATTRS{serial}=="X1"' in (tmp_path / "99-meshcore.rules").read_text(), \
        "the meshcore fix lost the operator's serial pin"
