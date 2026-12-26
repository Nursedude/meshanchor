"""install_noc.sh makes rnsd.service once, for the operator, and never rewrites it.

2026-12-26: every run wrote the unit whole as User=root, so running the
installer again turned an operator's rnsd into a root one without its options.
"""
import getpass
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "lib" / "unit_render.sh"
INSTALL = ROOT / "scripts" / "install_noc.sh"
ME = getpass.getuser()


def _install(tmp_path, unit, user):
    script = tmp_path / "run.sh"
    script.write_text(f'set -u\n. "{LIB}"\nma_install_rnsd_unit "$1" /x/rnsd "$2"\n')
    return subprocess.run(["bash", str(script), str(unit), user],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(ME == "root", reason="needs a login that is not root")
def test_a_new_unit_runs_as_the_operator(tmp_path):
    unit = tmp_path / "rnsd.service"
    r = _install(tmp_path, unit, ME)
    assert r.returncode == 0, r.stderr
    lines = unit.read_text().splitlines()
    assert f"User={ME}" in lines and "User=root" not in lines
    assert "ExecStart=/x/rnsd --config /etc/reticulum --service" in lines
    assert "StartLimitBurst=5" in lines[:lines.index("[Service]")]


@pytest.mark.parametrize("body", [
    "[Service]\nUser=op\nExecStart=/home/op/rnsd --config /home/op/rns\nEnvironment=A=b\n",
    "[Service]\nUser=root\nExecStart=/x/rnsd --service\n", ""])
def test_a_unit_that_exists_is_kept(tmp_path, body):
    unit = tmp_path / "rnsd.service"
    unit.write_text(body)
    assert _install(tmp_path, unit, ME).returncode == 3
    assert unit.read_text() == body


@pytest.mark.parametrize("target", ["/dev/null", "/nowhere/rnsd.service"])
def test_a_masked_or_dangling_unit_is_kept(tmp_path, target):
    unit = tmp_path / "rnsd.service"
    unit.symlink_to(target)
    assert _install(tmp_path, unit, ME).returncode == 3
    assert unit.is_symlink()


@pytest.mark.parametrize("user", ["", "root", "no-such-login-here"])
def test_no_operator_writes_no_unit_and_says_so(tmp_path, user):
    unit = tmp_path / "rnsd.service"
    r = _install(tmp_path, unit, user)
    assert r.returncode == 1 and r.stderr.strip() and not unit.exists()


def test_the_installer_has_no_second_writer():
    text = INSTALL.read_text()
    assert 'ma_install_rnsd_unit "$rnsd_unit"' in text
    assert not re.search(r"(>|tee|cp .*|mv .*)\s*/etc/systemd/system/rnsd\.service\s", text)


def _between(text, start, end):
    i = text.index(start)
    return text[i:text.index(end, i)]


STUBS = """
systemctl() {{ echo "systemctl $*" >> "$LOG"; [[ "$1" == is-enabled ]] && return $ENABLED; return 0; }}
id() {{ if [[ "$SUDO_USER" == nobody-here && "$1" == -un ]]; then echo root; else command id "$@"; fi; }}
usermod() {{ echo "usermod $*" >> "$LOG"; }}
sleep() {{ :; }}
mf_systemctl_confirm() {{ echo "confirm $*" >> "$LOG"; return 0; }}
python3() {{ echo "python3 $*" >> "$LOG"; [[ $HANDOVER == works ]] && chmod 1775 "{etc}"; return 0; }}
"""


def _block(tmp_path, *, unit=None, link=None, tree=False, enabled=True, handover="works",
           user=ME):
    """The installer's own rnsd lines, run on folders of ours with its tools stubbed."""
    text = INSTALL.read_text()
    etc, units, log = tmp_path / "reticulum", tmp_path / "units", tmp_path / "log"
    units.mkdir(exist_ok=True)
    log.write_text("")
    path = units / "rnsd.service"
    if unit is not None:
        path.write_text(unit)
    if link:
        path.symlink_to(link)
    if tree:
        (etc / "storage").mkdir(parents=True)
        etc.chmod(0o1775)
        (etc / "storage").chmod(0o700)
    body = (_between(text, '    echo "  Creating /etc/reticulum/', "    # Deploy reticulum config")
            + _between(text, "    # Create systemd service (deploy", "    # IPv6-DAD wait drop-in")
            + _between(text, "    systemctl daemon-reload\n    # rnsd:", "\nelse\n"))
    body = body.replace("/etc/reticulum", str(etc)).replace("/etc/systemd/system", str(units))
    script = tmp_path / "block.sh"
    script.write_text("set -e\nRED=; GREEN=; YELLOW=; CYAN=; NC=\n"
                      f'MF_SCRIPT_DIR="{ROOT}/scripts"; INSTALL_DIR=/nowhere; VENV_DIR=/nowhere\n'
                      f'. "{LIB}"\n' + STUBS.format(etc=etc) + body)
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LOG": str(log), "SUDO_USER": user,
                            "USER": user, "ENABLED": "0" if enabled else "1", "HANDOVER": handover})
    assert r.returncode == 0, r.stderr
    return SimpleNamespace(out=r.stdout + r.stderr, did=log.read_text(), unit=path, etc=etc)


OPS = f"[Service]\nUser={ME}\nExecStart=/x/rnsd --service\n"
needs_login = pytest.mark.skipif(ME == "root", reason="needs a login that is not root")


@needs_login
def test_a_fresh_box(tmp_path):
    b = _block(tmp_path)
    assert f"User={ME}" in b.unit.read_text() and b.unit.stat().st_mode & 0o777 == 0o644
    assert b.did.index("apply --user") < b.did.index("systemctl enable rnsd") < b.did.index("systemctl start rnsd")
    assert "was not handed" not in b.out and (b.etc / "storage" / "ratchets").is_dir()


@needs_login
def test_a_hand_over_that_did_not_happen_is_said(tmp_path):
    """Review r1: the tool exits 0 when it skipped the tree, so the tree is looked at."""
    assert "was not handed" in _block(tmp_path, handover="skipped").out


@needs_login
def test_a_second_run_changes_nothing_that_works(tmp_path):
    """Review r1: chmod 755 on every run took the folder away from rnsd's user."""
    b = _block(tmp_path, unit=OPS, tree=True)
    assert b.unit.read_text() == OPS
    assert b.etc.stat().st_mode & 0o7777 == 0o1775
    assert (b.etc / "storage").stat().st_mode & 0o7777 == 0o700
    assert "apply --user" not in b.did and "usermod" not in b.did
    assert "runs as root" not in b.out and "systemctl enable" not in b.did


def test_a_root_unit_is_kept_and_named(tmp_path):
    b = _block(tmp_path, unit="[Service]\nUser=root\nExecStart=/x/rnsd\n", tree=True)
    assert "runs as root" in b.out and "confirm rnsd" in b.did


def test_a_drop_in_user_counts(tmp_path):
    (tmp_path / "units" / "rnsd.service.d").mkdir(parents=True)
    (tmp_path / "units" / "rnsd.service.d" / "user.conf").write_text("[Service]\nUser=op\n")
    units = tmp_path / "units"
    (units / "rnsd.service").write_text("[Service]\nUser=root\n")
    r = subprocess.run(["bash", "-c", f'. "{LIB}"; _ma_unit_user "{units}/rnsd.service"'],
                       capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "op"


def test_a_disabled_rnsd_stays_disabled(tmp_path):
    b = _block(tmp_path, unit=OPS, enabled=False)
    assert "systemctl enable" not in b.did and "systemctl start" not in b.did
    assert "not enabled" in b.out


@pytest.mark.parametrize("case", [{"link": "/dev/null"}, {"link": "/nowhere/x"}, {"unit": ""},
                                  {"user": "nobody-here"}])
def test_no_usable_unit_starts_nothing_and_claims_nothing(tmp_path, case):
    b = _block(tmp_path, **case)
    if "user" in case:
        assert not b.unit.exists() and "NOT made" in b.out
    assert "systemctl start" not in b.did and "confirm" not in b.did
    assert "runs as root" not in b.out and "enabled and active" not in b.out


@pytest.mark.parametrize("login", ["0", "root"])
def test_uid_0_is_no_operator_by_any_name(tmp_path, login):
    unit = tmp_path / "rnsd.service"
    assert _install(tmp_path, unit, login).returncode == 1 and not unit.exists()


def test_rns_comes_from_the_pinned_list():
    """2026-12-26, pip dry run: a bare `rns` put stock 1.6.2 over the fork."""
    text = INSTALL.read_text().replace("\\\n", " ")
    lines = [ln for ln in text.splitlines() if "mf_pip_install" in ln and not ln.lstrip().startswith("#")]
    assert any("requirements/rns.txt" in ln for ln in lines)
    assert not [ln for ln in lines if re.search(r"""[\s'"](rns|lxmf)(?=[\s'"=<>~!;]|$)""", ln)]
