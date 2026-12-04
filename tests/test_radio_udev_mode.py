"""SEC-3/A twin (MeshForge 414fd292, 2026-12-04): radio udev rules are
GROUP-scoped, never world-open.

MeshAnchor had four writers granting MODE="0666": the installer heredoc
(99-meshtastic.rules), DeviceScanner.generate_udev_rules(), and the operator-
copied scripts/99-meshcore.rules (0666 with NO group). setup_permissions.sh
was already 0660 and is pinned. 0666 lets any local user TX on the air, read
the radio's traffic, or reflash an ESP32 over USB.

Tightening is only safe if every opener keeps access. Measured 2026-12-04
(read-only): meshanchor-server's /dev/ttyACM0 (= /dev/ttyMeshCore) is
root:dialout 0666, opened only by the operator's python (operator in dialout);
meshcore-radio.service carries SupplementaryGroups=dialout; MeshForge measured
the other 10 boxes the same way (root / meshtasticd user dialout+spi /
operator dialout). But MeshAnchor's installer granted dialout to NOBODY — 0666
was what let an operator-run rnsd open an RNode on a fresh box. So the grant
moves in with the mode, and the tests below run the REAL install function
(scripts/lib/radio_udev.sh) with the privileged commands stubbed on PATH:
behaviour, not text (MeshForge Fable r2: a text pin passed with the grant
commented out or prefixed by `$INSTALL_RNS &&`).
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

INSTALL = _ROOT / "scripts" / "install_noc.sh"
LIB = _ROOT / "scripts" / "lib" / "radio_udev.sh"
MESHCORE_RULES = _ROOT / "scripts" / "99-meshcore.rules"
SETUP_PERMS = _ROOT / "scripts" / "setup_permissions.sh"
SCANNER = _ROOT / "src" / "utils" / "device_scanner.py"

_MODE = re.compile(r'MODE="([0-7]{3,4})"')
_GROUP = re.compile(r'GROUP="([^"]+)"')


def _rule_lines(text: str) -> list[str]:
    return [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def _assert_group_scoped(rules: list[str], who: str) -> None:
    assert rules, f"{who}: no rules found — the extractor is blind, not the rules clean"
    for rule in rules:
        m = _MODE.search(rule)
        assert m, f"{who}: rule without MODE (inherits who-knows-what): {rule}"
        mode = int(m.group(1), 8)
        assert mode & 0o007 == 0, f"{who}: grants OTHER access ({m.group(1)}): {rule}"
        assert mode & 0o060 == 0o060, f"{who}: group cannot read+write ({m.group(1)}): {rule}"
        assert _GROUP.search(rule), f"{who}: MODE without GROUP: {rule}"


# ── the install function, run for real with stubs ─────────────────────────


def _stub_bin(tmp_path: Path, *, fail: tuple[str, ...] = ()) -> tuple[Path, Path]:
    """PATH dir whose groupadd/usermod/udevadm/id only LOG their argv."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in ("groupadd", "usermod", "udevadm"):
        rc = 1 if name in fail else 0
        p = bindir / name
        p.write_text(f'#!/bin/bash\necho "{name} $*" >> "{log}"\nexit {rc}\n')
        p.chmod(0o755)
    # `id -nG <user>` → not yet in dialout (so the "joins dialout" line shows)
    p = bindir / "id"
    p.write_text('#!/bin/bash\nif [[ "$1" == "-nG" ]]; then echo "users"; exit 0; fi\n'
                 'exec /usr/bin/id "$@"\n')
    p.chmod(0o755)
    return bindir, log


def _run_install(tmp_path: Path, rules: Path, operator: str, *, fail=()) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir, log = _stub_bin(tmp_path, fail=fail)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C"}
    script = f'set -e\n. "{LIB}"\nma_install_radio_udev "{rules}" "{operator}"\necho DONE\n'
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       timeout=30, env=env, stdin=subprocess.DEVNULL)
    calls = log.read_text().splitlines() if log.exists() else []
    return p, calls


def test_fresh_box_grants_groups_BEFORE_writing_group_scoped_rules(tmp_path):
    rules = tmp_path / "99-meshtastic.rules"
    p, calls = _run_install(tmp_path, rules, "alice")
    assert p.returncode == 0 and "DONE" in p.stdout, p.stdout + p.stderr
    assert rules.exists(), "fresh box: rules not written"
    written = _rule_lines(rules.read_text())
    _assert_group_scoped(written, "ma_install_radio_udev")
    # the groups the rules name: spi created, operator in every serial group
    groups = {_GROUP.search(r).group(1) for r in written}
    serial = {_GROUP.search(r).group(1) for r in written
              if 'SUBSYSTEM=="tty"' in r or 'SUBSYSTEM=="usb"' in r}
    for g in serial:
        assert f"usermod -aG {g} alice" in calls, (g, calls)
    for g in groups - serial:
        assert any(re.fullmatch(rf"groupadd .*\b{g}", c) for c in calls), (g, calls)
    # ORDER: every grant precedes the udev reload (the moment rules apply)
    reload_at = next(i for i, c in enumerate(calls) if c.startswith("udevadm control"))
    grant_at = [i for i, c in enumerate(calls) if c.startswith(("groupadd", "usermod"))]
    assert grant_at and max(grant_at) < reload_at, calls
    assert "joins dialout" in p.stdout, "operator not told to re-login"
    assert "could not add" not in p.stdout


def test_spidev_rule_matches_the_meshtasticd_package(tmp_path):
    """meshtasticd's 60-meshtasticd.rules says spidev GROUP="spi"; ours runs
    later and must not move the device to a group its user lacks."""
    rules = tmp_path / "r"
    _run_install(tmp_path, rules, "alice")
    spi = [r for r in _rule_lines(rules.read_text()) if 'SUBSYSTEM=="spidev"' in r]
    assert spi, "no spidev rule written — update this pin deliberately"
    assert all('GROUP="spi"' in r for r in spi), spi


def test_existing_file_is_kept_and_a_world_open_one_is_named(tmp_path):
    rules = tmp_path / "99-meshtastic.rules"
    old = 'SUBSYSTEM=="spidev", MODE="0666", GROUP="spi"\n'
    rules.write_text(old)
    p, calls = _run_install(tmp_path, rules, "alice")
    assert p.returncode == 0, p.stderr
    assert rules.read_text() == old, "an existing (maybe operator-edited) file was rewritten"
    assert f"Keeping existing {rules} (not rewritten)" in p.stdout
    assert "opens radios to every local user" in p.stdout
    assert not any(c.startswith("udevadm") for c in calls), calls
    # the grant still happens — an upgraded box tightened later needs it
    assert "usermod -aG dialout alice" in calls


def test_existing_group_scoped_file_gets_no_false_warning(tmp_path):
    rules = tmp_path / "r"
    rules.write_text('SUBSYSTEM=="spidev", MODE="0660", GROUP="spi"\n')
    p, _ = _run_install(tmp_path, rules, "alice")
    assert "Keeping existing" in p.stdout
    assert "opens radios to every local user" not in p.stdout


def test_no_operator_refuses_before_any_action(tmp_path):
    """MeshForge Fable r2: an unresolved operator granted `usermod -aG
    dialout ` (empty) and carried on into the rules."""
    for who in ("", "root"):
        rules = tmp_path / f"r{who}"
        sub = tmp_path / f"t{who or 'empty'}"
        sub.mkdir()
        p, calls = _run_install(sub, rules, who)
        assert p.returncode != 0 and "DONE" not in p.stdout, (who, p.stdout)
        assert calls == [] and not rules.exists(), (who, calls)


def test_failed_grant_warns_but_rules_still_land(tmp_path):
    rules = tmp_path / "r"
    p, _ = _run_install(tmp_path, rules, "alice", fail=("groupadd", "usermod"))
    assert p.returncode == 0, p.stderr
    assert "could not create group spi" in p.stdout
    assert "could not add alice to dialout" in p.stdout
    assert "joins dialout" not in p.stdout, "said 'joins' for a grant that failed (r1 F6)"
    assert rules.exists()


# ── the installer wires the function, ahead of everything radio ────────────


def _phase3_start(lines: list[str]) -> int:
    """The `if $INSTALL_MESHTASTICD; then` that opens phase [3/8] — the
    installer has FIVE such lines (an earlier one is a nested detection
    check; extracting from it ran the wrong code — caught by the r1 fold's
    own red baseline). Exactly one must precede the [3/8] banner directly."""
    hits = [n for n, l in enumerate(lines)
            if l.strip() == "if $INSTALL_MESHTASTICD; then"
            and n + 1 < len(lines) and "[3/8] Installing meshtasticd" in lines[n + 1]]
    assert len(hits) == 1, f"phase 3 block anchor not unique/found: {hits}"
    return hits[0]


def _meshtasticd_block() -> list[str]:
    lines = INSTALL.read_text().splitlines()
    i = _phase3_start(lines)
    j = next(n for n, l in enumerate(lines[i:], i) if "load_ch341_driver" in l)
    return [l.strip() for l in lines[i + 1:j] if l.strip() and not l.lstrip().startswith("#")]


def test_installer_calls_the_function_with_a_resolved_operator_first():
    code = _meshtasticd_block()
    calls = [n for n, l in enumerate(code)
             if l.startswith('ma_install_radio_udev "$UDEV_RULES_FILE" "$RADIO_OPERATOR"')]
    assert len(calls) == 1, f"installer does not call ma_install_radio_udev exactly once: {code}"
    # A plain assignment: inside "$(...)" a failure only killed the subshell;
    # `|| true` would carry an empty operator on (set -e must stop here).
    res = [n for n, l in enumerate(code)
           if re.fullmatch(r'RADIO_OPERATOR="\$\(ma_resolve_unit_user ""\)"', l)]
    assert res and res[0] < calls[0], code
    src = [n for n, l in enumerate(code) if re.fullmatch(r'\. "\$MF_SCRIPT_DIR/lib/(unit_render|radio_udev)\.sh"', l)]
    assert len(src) == 2 and max(src) < res[0], code


def _run_installer_block(tmp_path, rules: Path, env_extra: dict) -> tuple[subprocess.CompletedProcess, list[str]]:
    """EXECUTE the installer's own meshtasticd block, up to (not including)
    load_ch341_driver, under set -e with the privileged commands stubbed (r1
    F3: the wiring was pinned by text only — `if $INSTALL_RNS`, `|| true`,
    an overwritten operator and `set +e` all survived). MeshAnchor's installer
    has no --dry-run, so the block is cut out of the real script verbatim."""
    lines = INSTALL.read_text().splitlines()
    i = _phase3_start(lines)
    j = next(n for n, l in enumerate(lines[i:], i) if "load_ch341_driver" in l)
    block = "\n".join(lines[i:j]) + "\n    echo REACHED_DRIVER\nfi\n"
    bindir, log = _stub_bin(tmp_path)
    (bindir / "sleep").write_text("#!/bin/bash\nexit 0\n")
    (bindir / "sleep").chmod(0o755)
    script = (f'set -e\nINSTALL_MESHTASTICD=true\nINSTALL_RNS=false\n'
              f'MF_SCRIPT_DIR="{_ROOT / "scripts"}"\nUDEV_RULES_FILE="{rules}"\n'
              f'{block}echo END\n')
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C", **env_extra}
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       timeout=30, env=env, stdin=subprocess.DEVNULL)
    calls = log.read_text().splitlines() if log.exists() else []
    return p, calls


def _me() -> str:
    import pwd
    return pwd.getpwuid(os.getuid()).pw_name


def test_installer_block_grants_the_resolved_operator_and_writes_rules(tmp_path):
    me = _me()
    if me == "root":
        import pytest
        pytest.skip("needs a non-root login to resolve as the operator")
    rules = tmp_path / "99-meshtastic.rules"
    p, calls = _run_installer_block(tmp_path, rules, {"MESHANCHOR_OPERATOR": me})
    assert p.returncode == 0 and "REACHED_DRIVER" in p.stdout, p.stdout + p.stderr
    assert f"usermod -aG dialout {me}" in calls, calls   # the RESOLVED operator, nobody else
    assert not [c for c in calls if c.startswith("usermod") and not c.endswith(f" {me}")], calls
    _assert_group_scoped(_rule_lines(rules.read_text()), "installer block")


def test_installer_block_stops_when_the_rules_cannot_be_written(tmp_path):
    """A failed install of the rules must stop the installer (set -e), not
    carry on to radio detection as if they were in place."""
    me = _me()
    if me == "root":
        import pytest
        pytest.skip("needs a non-root login to resolve as the operator")
    rules = tmp_path / "no-such-dir" / "99-meshtastic.rules"
    p, _ = _run_installer_block(tmp_path, rules, {"MESHANCHOR_OPERATOR": me})
    assert p.returncode != 0 and "REACHED_DRIVER" not in p.stdout, p.stdout


def test_installer_block_stops_before_any_grant_without_an_operator(tmp_path):
    rules = tmp_path / "r"
    p, calls = _run_installer_block(
        tmp_path, rules, {"MESHANCHOR_OPERATOR": "no-such-user-sec3a"})
    assert p.returncode != 0 and "REACHED_DRIVER" not in p.stdout, p.stdout
    assert calls == [] and not rules.exists(), calls


def test_rules_path_is_the_real_udev_dir_and_not_env_overridable():
    text = INSTALL.read_text()
    assert re.search(r'^UDEV_RULES_FILE="/etc/udev/rules\.d/99-meshtastic\.rules"(\s|$)',
                     text, re.M), "rules path changed or made env-overridable"
    assert len(re.findall(r"^\s*UDEV_RULES_FILE=", text, re.M)) == 1


def test_installer_has_no_second_rules_writer():
    assert "<< 'UDEV_RULES'" not in INSTALL.read_text(), \
        "the installer writes rules itself again — use ma_install_radio_udev"


# ── every other writer ─────────────────────────────────────────────────────


def test_device_scanner_udev_rules_are_group_scoped():
    from utils.device_scanner import DeviceScanner
    _assert_group_scoped(_rule_lines(DeviceScanner().generate_udev_rules()),
                         "DeviceScanner.generate_udev_rules")


def test_meshcore_rules_are_group_scoped_dialout():
    """99-meshcore.rules had MODE="0666" and NO group. meshcore-radio.service
    runs as the operator with SupplementaryGroups=dialout, so dialout is the
    group that keeps it working."""
    rules = _rule_lines(MESHCORE_RULES.read_text())
    _assert_group_scoped(rules, "99-meshcore.rules")
    assert all('GROUP="dialout"' in r for r in rules), rules
    unit = (_ROOT / "scripts" / "meshcore-radio.service").read_text()
    assert re.search(r"^SupplementaryGroups=.*\bdialout\b", unit, re.M), \
        "meshcore-radio.service lost dialout — the 0660 rule would lock it out"
    assert "0666" not in unit, "unit comment still says the device is 0666"


def test_setup_permissions_udev_rules_are_group_scoped():
    lines = SETUP_PERMS.read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if "99-meshtastic.rules << 'EOF'" in l)
    j = next(n for n in range(i + 1, len(lines)) if lines[n] == "EOF")
    _assert_group_scoped(_rule_lines("\n".join(lines[i + 1:j])), "setup_permissions.sh")


def test_setup_permissions_creates_groups_before_granting_or_writing_rules():
    code = _rule_lines(SETUP_PERMS.read_text())
    code = [l.strip() for l in code]
    first = {k: next((n for n, l in enumerate(code) if l.startswith(k)), None)
             for k in ("usermod", "cat > /etc/udev", "udevadm trigger")}
    assert None not in first.values(), f"setup_permissions.sh changed shape: {first}"
    for g in ("gpio", "spi", "i2c"):
        at = next((n for n, l in enumerate(code) if re.match(rf"groupadd\b.*\b{g}$", l)), None)
        assert at is not None and at < min(first.values()), \
            f"group {g!r} not created before usermod/rules/trigger"


def test_no_world_open_mode_anywhere_in_a_udev_writer():
    for f in (INSTALL, LIB, SETUP_PERMS, SCANNER, MESHCORE_RULES):
        hits = [n for n, l in enumerate(f.read_text().splitlines(), 1)
                for m in re.finditer(r'MODE\s*:?=\s*\\?"([0-7]{3,4})\\?"', l)
                if int(m.group(1), 8) & 0o007]
        assert not hits, f"{f.name}: world-accessible MODE at lines {hits}"
