"""SEC-3/B MeshAnchor port — review r3 folds (Fable, 2026-12-04, reproduced).

M-1: the install refusal told the operator to remove deploy_noc.sh's
     01-meshanchor.conf, and deploy_noc.sh put it back on its next run (and
     restarted mosquitto into the collision). It now skips its drop while the
     Broker Manager's meshanchor.conf exists.
M-2: half folded 2026-12-25 — the scan now reads the main config and its
     include_dir files too; a duplicated password_file/acl_file still stops
     mosquitto. Named in SECURITY.md; next slice = an install that verifies
     the restart and restores the previous files on failure.
L-2: a failed Activate left "Active: Yes" (set_active_profile now stages on
     copies). L-3: ensure_default_profiles returned profiles it never saved.
L-4: a store of only unloadable entries was an unexplained empty list.
L-5: "cannot open" was offered a move-aside like "corrupt". L-6: a symlinked
     store was moved and its target chmod'ed. L-7: reach lines contradicted
     the installed line on a box with 01-meshanchor.conf.
Survivors pinned: B03 (unreadable sibling = clear), B07 (.N increment),
H07 (move-aside default No), H16/H17 (repair offered at both menu entries),
H18 (Move Failed path).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "launcher_tui"))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
import utils.broker_profiles as bp  # noqa: E402
from utils.broker_profiles import create_private_profile  # noqa: E402

DEPLOY = ROOT / "scripts" / "deploy_noc.sh"


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "broker_profiles.json"
    with patch("utils.broker_profiles._get_profiles_path", return_value=path), \
            patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        yield path


def _broker():
    from handlers.broker import BrokerHandler
    ctx = make_handler_context()
    h = BrokerHandler()
    h.set_context(ctx)
    return h, ctx


def _calls(ctx, kind):
    return [c[1] for c in ctx.dialog.calls if c[0] == kind]


# --- M-1: deploy_noc.sh never re-drops beside the Broker Manager's config ----

def _run_deploy_mosquitto_block(tmp_path, tui_conf_exists: bool):
    """EXECUTE deploy_noc.sh's own mosquitto block (cut verbatim) with run/log
    stubbed: what it would install and restart, not what its text says."""
    lines = DEPLOY.read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if l.startswith('mosquitto_conf_src='))
    j = next(n for n in range(i, len(lines)) if lines[n] == "fi")
    tui = tmp_path / "meshanchor.conf"
    if tui_conf_exists:
        tui.write_text("listener 1883 localhost\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "mosquitto").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "mosquitto").chmod(0o755)
    script = ("set -e\nREPO_ROOT=" + str(ROOT) + "\n"
              'run() { echo "RUN $*"; }\nlog() { echo "LOG $*"; }\n'
              + "\n".join(lines[i:j + 1]) + "\n")
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "MESHANCHOR_MOSQUITTO_TUI_CONF": str(tui)}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          timeout=30, env=env)


def test_deploy_noc_skips_its_drop_while_the_broker_manager_owns_the_config(tmp_path):
    p = _run_deploy_mosquitto_block(tmp_path, tui_conf_exists=True)
    assert p.returncode == 0, p.stderr
    assert "RUN" not in p.stdout, f"deploy_noc acted beside meshanchor.conf: {p.stdout}"
    assert "skipping" in p.stdout


def test_deploy_noc_still_drops_and_restarts_on_a_fresh_box(tmp_path):
    p = _run_deploy_mosquitto_block(tmp_path, tui_conf_exists=False)
    assert p.returncode == 0, p.stderr
    assert "01-meshanchor.conf" in p.stdout and "restart mosquitto" in p.stdout


def test_deploy_noc_checks_the_path_install_writes():
    m = re.search(r'mosquitto_tui_conf="\$\{MESHANCHOR_MOSQUITTO_TUI_CONF:-([^}]+)\}"',
                  DEPLOY.read_text())
    assert m and m.group(1) == str(bp._scan.MESHANCHOR_CONF_PATH), "two paths for one file (hfm #5)"


# --- L-2: a failed activate changes nothing on screen ------------------------

def test_failed_activate_leaves_the_callers_flags_alone(store):
    a = create_private_profile(name="a", password="pw"); a.is_active = True
    b = create_private_profile(name="b", password="pw")
    store.write_text("{truncated")
    assert bp.set_active_profile("b", {"a": a, "b": b}) is False
    assert a.is_active is True and b.is_active is False


def test_successful_activate_flips_the_callers_flags(store):
    a = create_private_profile(name="a", password="pw"); a.is_active = True
    b = create_private_profile(name="b", password="pw")
    assert bp.set_active_profile("b", {"a": a, "b": b}) is True
    assert a.is_active is False and b.is_active is True
    assert json.loads(store.read_text())["active_profile"] == "b"


# --- L-3: defaults never returned unsaved ------------------------------------

def test_defaults_that_did_not_save_are_not_returned(store):
    with patch("utils.broker_profiles.save_profiles", return_value=False):
        assert bp.ensure_default_profiles() == {}


# --- L-4 / L-5 / L-6 / B07 / H07 / H18: the repair offer ---------------------

def test_unloaded_profiles_are_named_not_hidden(store):
    store.write_text(json.dumps({"profiles": {"big": {
        "name": "big", "broker_type": "custom", "host": "h", "port": 70000}}}))
    h, ctx = _broker()
    h._offer_store_repair()
    boxes = _calls(ctx, "msgbox")
    assert boxes and boxes[0][0] == "Profiles Not Loaded" and "big" in boxes[0][1]
    assert not _calls(ctx, "yesno")


def test_an_inaccessible_store_is_never_moved_aside(store):
    store.write_text(json.dumps({"profiles": {}}))
    with patch("utils.broker_profiles.open", side_effect=PermissionError(13, "denied"),
               create=True):
        problem = bp.profile_store_problem()
        assert problem.startswith(bp.STORE_NO_ACCESS)
        assert bp.move_unreadable_profile_store() is None
        h, ctx = _broker()
        h._offer_store_repair()
    assert not _calls(ctx, "yesno"), "offered to move a maybe-healthy store"
    assert _calls(ctx, "msgbox")[0][0] == "Profile Store Not Accessible"
    assert store.exists()


def test_a_symlinked_store_is_never_moved_or_chmodded(tmp_path):
    target = tmp_path / "real.json"
    target.write_text("{truncated")
    target.chmod(0o644)
    link = tmp_path / "broker_profiles.json"
    link.symlink_to(target)
    with patch("utils.broker_profiles._get_profiles_path", return_value=link):
        assert bp.move_unreadable_profile_store() is None
    assert link.is_symlink() and (target.stat().st_mode & 0o777) == 0o644


def test_a_second_move_aside_never_overwrites_the_first(store):
    store.write_text("{one")
    first = bp.move_unreadable_profile_store()
    store.write_text("{two")
    second = bp.move_unreadable_profile_store()
    assert first != second
    assert first.read_text() == "{one" and second.read_text() == "{two"


def test_move_aside_asks_default_no(store):
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._yesno_returns = [False]
    with patch.object(ctx.dialog, "yesno", wraps=ctx.dialog.yesno) as yn:
        h._offer_store_repair()
    assert yn.call_args.kwargs.get("default_no") is True


def test_a_failed_move_says_so(store):
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._yesno_returns = [True]
    with patch("utils.broker_profiles.os.rename", side_effect=OSError(30, "read-only")):
        h._offer_store_repair()
    assert any(b[0] == "Move Failed" for b in _calls(ctx, "msgbox"))
    assert store.read_text() == "{truncated"


@pytest.mark.parametrize("menu", ["_broker_menu", "_broker_profiles_menu"])
def test_both_menu_entries_offer_the_repair(store, menu):
    h, ctx = _broker()
    ctx.dialog._menu_returns = ["back"]
    with patch.object(type(h), "_offer_store_repair") as offer:
        getattr(h, menu)()
    offer.assert_called_once()


# --- B03: an unreadable sibling is not a clear -------------------------------

def test_an_unreadable_sibling_is_unknown_never_clear(tmp_path):
    f = tmp_path / "01-x.conf"
    f.write_text("listener 1883\n")
    with patch("utils.mosquitto_conf_scan.os.open", side_effect=PermissionError(13, "denied")):
        state, hits = bp.port_claim(1883, tmp_path)
    assert state == "unknown" and "unreadable" in hits[0][1]
    assert "Refused" in bp.port_claim_refusal(1883, (state, hits))


# --- L-7: reach lines agree with the installed line --------------------------

def test_reach_never_says_nothing_serves_when_a_sibling_does():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    sib = [("/etc/mosquitto/conf.d/01-meshanchor.conf", "listener 1883 127.0.0.1")]
    with patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=sib), \
            patch("utils.broker_profiles.installed_listener", return_value=("absent", "")):
        h, _ = _broker()
        text = "\n".join(h._reach_lines(p))
    assert "01-meshanchor.conf" in text
    assert "Install Mosquitto Config first" not in text and "nothing" not in text.lower()


def test_move_aside_never_replaces_a_dangling_symlink_backup_name(store, tmp_path):
    """A dangling `.unreadable.1` symlink is a TAKEN name: exists() followed
    it, read False and os.rename REPLACED it (path_present port review, 12-07)."""
    taken = store.with_name(store.name + ".unreadable.1")
    taken.symlink_to(tmp_path / "nowhere")
    store.write_text("{corrupt")
    backup = bp.move_unreadable_profile_store()
    assert backup == store.with_name(store.name + ".unreadable.2")
    assert taken.is_symlink() and backup.read_text() == "{corrupt"
