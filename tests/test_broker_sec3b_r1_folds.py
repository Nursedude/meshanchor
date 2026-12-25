"""SEC-3/B MeshAnchor port — review r1 folds (Fable, 2026-12-04, all reproduced).

#2 rollback: old code raises TypeError on an unknown `lan_listener` field, skips
   every profile, and ensure_default_profiles overwrote the store with defaults.
   -> lan_listener is stored only when ON.
#3 the new __post_init__ validation skipped entries the old TUI could write
   (port 70000), and the next save deleted them with their passwords; a store
   whose every entry was skipped got defaults written over it.
   -> save_profiles carries unparsed entries through; an unreadable store
   refuses saves; defaults only into a truly empty store. (A minimal guard,
   not MeshForge's full F8 v2 port.)
#4 the profile menu's "Show Radio Setup Commands" gave other-node radio
   commands with no installed-reach line.
#5 custom-broker port 0/70000 passed isdigit() then crashed in __post_init__.
#6 `mosquitto_passwd -c` rewrites the file: the success text says so.
M12/H24 survivors: the stderr password scrub and a failed LAN-toggle save's
   message were untested.
"""
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.dirname(__file__))

from handler_test_utils import make_handler_context  # noqa: E402
import utils.broker_profiles as bp  # noqa: E402
from utils.broker_profiles import (  # noqa: E402
    create_custom_profile, create_private_profile,
)


@pytest.fixture(autouse=True)
def _no_box_conf_d():
    """sibling_listeners reads the box's /etc/mosquitto/conf.d — pinned
    empty unless a test sets it (ambient state, never a verdict input)."""
    with patch("utils.mosquitto_conf_scan.sibling_listeners", return_value=[]):
        yield


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "broker_profiles.json"
    with patch("utils.broker_profiles._get_profiles_path", return_value=path):
        yield path


def _write(path, profiles, active=None):
    path.write_text(json.dumps({"profiles": profiles, "active_profile": active}))


def _good(name="mine", **kw):
    d = {"name": name, "broker_type": "custom", "host": "mqtt.example.net",
         "port": 1883, "username": "u", "password": "pw"}
    d.update(kw)
    return d


# --- #2 rollback ---------------------------------------------------------

def test_a_loopback_profile_is_stored_without_the_new_field(store):
    p = create_private_profile(name="meshanchor_private", password="pw")
    assert bp.save_profiles({p.name: p})
    entry = json.loads(store.read_text())["profiles"]["meshanchor_private"]
    assert "lan_listener" not in entry, "pre-SEC-3/B code cannot load this entry"


def test_a_lan_profile_stores_the_field_and_round_trips(store):
    p = create_private_profile(name="meshanchor_private", password="pw")
    p.lan_listener = True
    assert bp.save_profiles({p.name: p})
    assert json.loads(store.read_text())["profiles"][p.name]["lan_listener"] is True
    assert bp.load_profiles()[p.name].lan_listener is True


# --- #3 carry-through / unreadable / defaults -----------------------------

def test_an_unparsed_entry_survives_a_save_of_the_others(store):
    _write(store, {"mine": _good(), "big": _good("big", port=70000)})
    loaded = bp.load_profiles()
    assert list(loaded) == ["mine"]
    assert bp.set_active_profile("mine", loaded)
    on_disk = json.loads(store.read_text())["profiles"]
    assert on_disk["big"] == _good("big", port=70000), "skipped entry deleted by a save"


def test_a_carried_entry_never_stays_active_beside_a_new_active(store):
    _write(store, {"mine": _good(), "big": _good("big", port=70000, is_active=True)},
           active="big")
    loaded = bp.load_profiles()
    assert bp.set_active_profile("mine", loaded)
    data = json.loads(store.read_text())
    assert data["active_profile"] == "mine"
    assert data["profiles"]["big"]["is_active"] is False


def test_replacing_an_unparsed_entry_by_name_writes_the_new_one(store):
    _write(store, {"big": _good("big", port=70000)})
    p = create_custom_profile(name="big", host="h.example", port=1884)
    assert bp.save_profiles({"big": p})
    assert json.loads(store.read_text())["profiles"]["big"]["port"] == 1884


@pytest.mark.parametrize("body", ["{not json", '["a list"]', '{"profiles": []}'])
def test_save_refuses_over_an_unreadable_store(store, body):
    store.write_text(body)
    p = create_private_profile(name="x", password="pw")
    assert bp.save_profiles({"x": p}) is False
    assert store.read_text() == body


def test_defaults_are_not_written_over_a_store_of_skipped_entries(store):
    _write(store, {"big": _good("big", port=70000)})
    assert bp.ensure_default_profiles() == {}
    assert list(json.loads(store.read_text())["profiles"]) == ["big"]


def test_defaults_are_not_written_over_an_unreadable_store(store):
    store.write_text("{not json")
    assert bp.ensure_default_profiles() == {}
    assert store.read_text() == "{not json"


def test_defaults_still_land_in_an_absent_or_empty_store(store):
    assert set(bp.ensure_default_profiles()) == {"meshanchor_private", "meshtastic_public"}
    _write(store, {})
    assert set(bp.ensure_default_profiles()) == {"meshanchor_private", "meshtastic_public"}


# --- #4 / #5 / H24: the TUI ----------------------------------------------

def _broker():
    from handlers.broker import BrokerHandler
    ctx = make_handler_context()
    h = BrokerHandler()
    h.set_context(ctx)
    return h, ctx


def _msgboxes(ctx, title=None):
    return [c[1] for c in ctx.dialog.calls
            if c[0] == "msgbox" and (title is None or c[1][0] == title)]


@pytest.mark.parametrize("installed,must", [
    (("loopback", "listener 1883 localhost"), "LOOPBACK ONLY"),
    (("absent", ""), "No MeshAnchor broker config is installed"),
    (("unreadable", "x"), "UNKNOWN"),
])
def test_profile_menu_radio_commands_say_the_installed_reach(installed, must):
    p = create_private_profile(name="meshanchor_private", password="pw")
    with patch("utils.broker_profiles.installed_listener", return_value=installed):
        h, ctx = _broker()
        ctx.dialog._menu_returns = ["radio", "back"]
        h._profile_detail_menu(p.name, {p.name: p})
    text = _msgboxes(ctx, "Radio MQTT Setup")[0][1]
    assert must in text
    assert text.index(must) < text.index("meshtastic"), "reach must precede the commands"


def test_profile_menu_radio_commands_for_a_custom_broker_carry_no_local_reach():
    p = create_custom_profile(name="mine", host="mqtt.example.net", port=1883)
    with patch("utils.broker_profiles.installed_listener", return_value=("loopback", "")):
        h, ctx = _broker()
        ctx.dialog._menu_returns = ["radio", "back"]
        h._profile_detail_menu(p.name, {p.name: p})
    assert "Installed:" not in _msgboxes(ctx, "Radio MQTT Setup")[0][1]


@pytest.mark.parametrize("port", ["0", "70000"])
def test_custom_broker_out_of_range_port_says_so_and_saves_nothing(port):
    h, ctx = _broker()
    ctx.dialog._inputbox_returns = ["mine", "mqtt.example.net", port]
    with patch("handlers.broker.save_profiles") as save:
        h._setup_custom_broker()             # must not raise
    save.assert_not_called()
    assert any("out of range" in m[1] for m in _msgboxes(ctx, "Invalid Port"))


def test_failed_lan_toggle_save_tells_the_operator_it_failed():
    p = create_private_profile(name="meshanchor_private", password="pw")
    with patch("handlers.broker.save_profiles", return_value=False), \
            patch("utils.broker_profiles.installed_listener", return_value=("absent", "")):
        h, ctx = _broker()
        ctx.dialog._yesno_returns = [True]
        ctx.report_action = MagicMock()
        assert h._toggle_lan_listener(p.name, p, {p.name: p}) is False
    args = ctx.report_action.call_args.args
    assert args[0] is False and "NOT saved" in args[4] and "NOTHING was saved" in args[4]


# --- #6 / M12: install text ----------------------------------------------

def _install(tmp_path, passwd_rc, stderr=""):
    conf = tmp_path / "etc" / "conf.d" / "meshanchor.conf"
    conf.parent.mkdir(parents=True)
    p = create_private_profile(username="meshanchor", password="s3cr3t-PW")
    with patch("utils.broker_profiles.os.geteuid", return_value=0), \
            patch("utils.broker_profiles.pwd.getpwnam",
                  return_value=MagicMock(pw_uid=111, pw_gid=116)), \
            patch("utils.broker_profiles.os.chown"), \
            patch("utils.broker_profiles.os.chmod"), \
            patch("utils.mosquitto_conf_scan.MESHANCHOR_CONF_PATH", conf), \
            patch("utils.broker_profiles.atomic_write_text"), \
            patch("utils.broker_profiles.subprocess.run",
                  return_value=MagicMock(returncode=passwd_rc, stderr=stderr, stdout="")):
        return bp.install_mosquitto_config(p)


def test_install_success_says_the_password_file_holds_only_this_account(tmp_path):
    ok, msg = _install(tmp_path, 0)
    assert ok is True
    assert "ONLY 'meshanchor'" in msg and "removed" in msg


def test_passwd_failure_text_never_carries_the_password(tmp_path):
    ok, msg = _install(tmp_path, 1, stderr="Error: bad args s3cr3t-PW here")
    assert ok is False
    assert "s3cr3t-PW" not in msg and "***" in msg
