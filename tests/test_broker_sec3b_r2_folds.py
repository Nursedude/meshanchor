"""SEC-3/B MeshAnchor port — review r2 folds (Fable, 2026-12-04, reproduced).

M-1 (introduced by the r1 store guard): save_profiles refuses over an
    unreadable store, but five TUI sites ignored its False and said "Setup
    Complete"/"Activated". Seam: ONE save path in the handler (_save) that says
    the failure and stops the flow, an in-app "move it aside" for an unreadable
    store, and one store reader (_read_store) for load/save/defaults.
L-1: load_profiles raised on shapes the guard called unreadable.
M-2: SECURITY.md's by-hand fix left bind_address (a second listener on 1883).
M-3 (pre-existing): deploy_noc.sh's 01-meshanchor.conf already listens on
    1883 -> Install + restart = "Address already in use". Install now refuses
    and names the file; the installed line says it.
M7b survivor: a carried active entry stays active when nothing else is.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "launcher_tui"))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
import utils.broker_profiles as bp  # noqa: E402
from utils.broker_profiles import create_private_profile  # noqa: E402

HANDLER = ROOT / "src" / "launcher_tui" / "handlers" / "broker.py"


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


def _titles(ctx, kind="msgbox"):
    return [c[1][0] for c in ctx.dialog.calls if c[0] == kind]


# --- M-1: one save path, failure said, flow stopped -------------------------

def test_the_handler_has_one_save_path():
    """Every profile write goes through _save (or the toggle's report_action);
    a new bare save_profiles(...) call would ignore the result again."""
    code = HANDLER.read_text()
    calls = [m.start() for m in re.finditer(r"\bsave_profiles\(", code)]
    defs = [code.index("def _save(self"), code.index("def _toggle_lan_listener(")]
    for at in calls:
        owner = max(d for d in defs if d < at) if any(d < at for d in defs) else None
        assert owner is not None, f"bare save_profiles call at offset {at}"
        nxt = code.find("\n    def ", owner + 10)
        assert at < nxt, f"save_profiles call outside _save/_toggle at offset {at}"


@pytest.mark.parametrize("flow,inputs", [
    ("_setup_private_broker", ["LongFast", "US", "meshanchor", "pw"]),
    ("_setup_public_broker", ["US", "LongFast"]),
    ("_setup_custom_broker", ["mine", "mqtt.example.net", "8883", "", "US", "LongFast", ""]),
])
def test_setup_over_an_unreadable_store_says_nothing_was_saved(store, flow, inputs):
    store.write_text("")                          # power-loss shape
    with patch("handlers.broker.check_mosquitto_installed", return_value=(True, "")), \
            patch("handlers.broker.os.geteuid", return_value=0), \
            patch("handlers.broker.install_mosquitto_config") as install:
        h, ctx = _broker()
        ctx.dialog._inputbox_returns = list(inputs)
        ctx.dialog._menu_returns = ["US", "LongFast"]
        ctx.dialog._yesno_returns = [True, True]
        getattr(h, flow)()
    titles = _titles(ctx)
    assert "Save Failed" in titles, titles
    assert not {"Setup Complete", "Public Broker Set", "Custom Broker Saved"} & set(titles)
    install.assert_not_called()
    assert store.read_text() == ""


def test_activate_over_an_unreadable_store_says_so(store):
    p = create_private_profile(name="x", password="pw")
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._menu_returns = ["activate", "back"]
    h._profile_detail_menu("x", {"x": p})
    assert "Save Failed" in _titles(ctx) and "Activated" not in _titles(ctx)


def test_delete_over_an_unreadable_store_keeps_the_profile_on_screen(store):
    a = create_private_profile(name="a", password="pw")
    b = create_private_profile(name="b", password="pw")
    profiles = {"a": a, "b": b}
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._menu_returns = ["delete", "back"]
    ctx.dialog._yesno_returns = [True]
    h._profile_detail_menu("b", profiles)
    assert "Save Failed" in _titles(ctx) and "Deleted" not in _titles(ctx)
    assert "b" in profiles


def test_failure_text_names_the_store_problem(store):
    store.write_text("[1, 2]")
    from handlers.broker import BrokerHandler
    text = BrokerHandler._save_failed_text()
    assert "NOTHING was saved" in text and "not a profile store" in text


def test_unreadable_store_is_offered_a_move_aside_and_defaults_follow(store):
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._yesno_returns = [True]
    h._offer_store_repair()
    backups = list(store.parent.glob("broker_profiles.json.unreadable.*"))
    assert len(backups) == 1 and backups[0].read_text() == "{truncated"
    assert (backups[0].stat().st_mode & 0o777) == 0o600
    assert set(bp.ensure_default_profiles()) == {"meshanchor_private", "meshtastic_public"}


def test_declined_move_aside_touches_nothing(store):
    store.write_text("{truncated")
    h, ctx = _broker()
    ctx.dialog._yesno_returns = [False]
    h._offer_store_repair()
    assert store.read_text() == "{truncated"
    assert not list(store.parent.glob("*.unreadable.*"))


def test_a_readable_store_is_never_offered_a_move(store):
    h, ctx = _broker()
    h._offer_store_repair()
    assert not _titles(ctx, "yesno")
    assert bp.move_unreadable_profile_store() is None


# --- L-1: one reader, never raises ------------------------------------------

@pytest.mark.parametrize("body", [b'{"profiles": null}', b"[]", b"null", b'"x"',
                                  b"\xff\xfe\x00bad", b""])
def test_load_never_raises_and_save_refuses_the_same_shapes(store, body):
    store.write_bytes(body)
    assert bp.load_profiles() == {}
    assert bp.profile_store_problem()
    assert bp.save_profiles({"x": create_private_profile(name="x", password="pw")}) is False
    assert store.read_bytes() == body


# --- M7b: carried active entry when nothing else is active -------------------

def test_a_carried_active_entry_stays_active_when_no_loaded_profile_is(store):
    bad = {"name": "big", "broker_type": "custom", "host": "h", "port": 70000,
           "is_active": True}
    store.write_text(json.dumps({"profiles": {"big": bad}, "active_profile": "big"}))
    p = create_private_profile(name="other", password="pw")
    assert bp.save_profiles({"other": p})
    assert json.loads(store.read_text())["profiles"]["big"]["is_active"] is True


# --- M-3: another conf.d file already on the port ---------------------------

def test_sibling_listeners_finds_deploy_noc_file(tmp_path):
    (tmp_path / "01-meshanchor.conf").write_text("# x\nlistener 1883 127.0.0.1\n")
    (tmp_path / "02-other.conf").write_text("listener 8883\nport 1884\n")
    (tmp_path / "meshanchor.conf").write_text("listener 1883 localhost\n")   # ours
    (tmp_path / "README").write_text("listener 1883\n")                      # not *.conf
    hits = bp._scan.sibling_listeners(1883, tmp_path)
    assert hits == [(str(tmp_path / "01-meshanchor.conf"), "listener 1883 127.0.0.1")]
    assert bp._scan.sibling_listeners(1884, tmp_path) == [
        (str(tmp_path / "02-other.conf"),
         "port 1884 (opens mosquitto's default listener, port 1884, every interface)")]


def test_install_refuses_on_a_sibling_listener_before_any_write(tmp_path):
    confd = tmp_path / "conf.d"
    confd.mkdir()
    (confd / "01-meshanchor.conf").write_text("listener 1883 127.0.0.1\n")
    p = create_private_profile(password="pw")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.mosquitto_conf_scan.MESHANCHOR_CONF_PATH", confd / "meshanchor.conf"), \
            patch("utils.broker_profiles.atomic_write_text") as w, \
            patch("utils.broker_profiles.subprocess.run") as run, \
            patch("utils.broker_profiles.pwd.getpwnam") as getpw:
        ok, msg = bp.install_mosquitto_config(p)
    assert ok is False
    assert "01-meshanchor.conf" in msg and "Address already in use" in msg
    w.assert_not_called(); run.assert_not_called(); getpw.assert_not_called()


def test_installed_line_names_the_sibling_when_ours_is_absent():
    from handlers.broker import BrokerHandler
    p = create_private_profile(password="pw")
    with patch("utils.mosquitto_conf_scan.sibling_listeners",
               return_value=[("/etc/mosquitto/conf.d/01-meshanchor.conf",
                              "listener 1883 127.0.0.1")]):
        line = BrokerHandler._installed_line(p, ("absent", ""))
    assert "01-meshanchor.conf" in line and "refused" in line


# --- M-2: the SECURITY.md by-hand fix, run on an old-shape file -------------

OLD_SHAPE = """\
listener 1883
protocol mqtt

bind_address 0.0.0.0

allow_anonymous false
password_file /etc/mosquitto/meshanchor_passwd
acl_file /etc/mosquitto/meshanchor_acl

persistence true
persistence_location /var/lib/mosquitto/

log_dest syslog
"""


def test_security_md_by_hand_broker_fix_leaves_one_loopback_listener(tmp_path):
    text = (ROOT / "SECURITY.md").read_text()
    row = next(l for l in text.splitlines() if "meshanchor.conf` written by" in l)
    m = re.search(r"`sudo sed -i ((?:-e '[^']+' )+)/etc/mosquitto/conf\.d/meshanchor\.conf`", row)
    assert m, "by-hand sed not found in the broker row"
    exprs = re.findall(r"-e '([^']+)'", m.group(1))
    f = tmp_path / "meshanchor.conf"
    f.write_text(OLD_SHAPE)
    argv = ["sed", "-i"]
    for e in exprs:
        argv += ["-e", e]
    subprocess.run(argv + [str(f)], check=True, timeout=10)
    directives = [l.split() for l in f.read_text().splitlines()
                  if l.strip() and not l.lstrip().startswith("#")]
    names = [d[0] for d in directives]
    assert "bind_address" not in names and "persistence" not in names \
        and "persistence_location" not in names
    listeners = [d for d in directives if d[0] == "listener"]
    assert listeners == [["listener", "1883", "localhost"]], listeners
