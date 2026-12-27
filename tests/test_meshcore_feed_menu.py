"""TUI screen of the community feed: what it saves, refuses and says."""

import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "launcher_tui"))

import gateway.config as gwc
import gateway.meshcore_feed as feed_mod
from handlers._meshcore_daemon import MeshCoreDaemonMixin


class Dialog:
    def __init__(self, *answers):
        self.answers, self.shown = list(answers), []

    def _next(self, *a, **kw):
        self.shown.append(" ".join(str(x) for x in a))
        return self.answers.pop(0) if self.answers else None
    menu = inputbox = passwordbox = _next

    def yesno(self, *a, **kw):              # the real one: Esc reads as False
        return self._next(*a) is True

    def msgbox(self, *a, **kw):
        self.shown.append(" ".join(str(x) for x in a))


@pytest.fixture
def screen(tmp_path, monkeypatch):
    path = tmp_path / "gateway.json"
    monkeypatch.setattr(gwc.GatewayConfig, "get_config_path", classmethod(lambda cls: path))
    monkeypatch.setattr(feed_mod, "login_path", lambda: tmp_path / "login.json")

    def run(*answers, unit="active", **meshcore):
        if meshcore or not path.exists():
            cfg = gwc.GatewayConfig()
            for k, v in meshcore.items():
                setattr(cfg.meshcore, k, v)
            assert cfg.save()
        m = MeshCoreDaemonMixin()
        dlg = Dialog(*answers)
        m.ctx = SimpleNamespace(dialog=dlg, notify_unwired=lambda *a: pytest.fail(str(a)))
        m._daemon_unit_state = lambda: unit
        restarts = []
        m._daemon_restart = lambda: restarts.append(1)
        m._meshcore_feed_menu()
        return SimpleNamespace(mc=json.loads(path.read_text())["meshcore"] if path.exists() else None,
                               shown="\n".join(dlg.shown), restarts=len(restarts), path=path)
    return run


READY = dict(observer_enabled=True, observer_iata="ITO",
             feed_host="corescope.example", feed_port=1884)


def test_the_whole_setup_from_nothing(screen):
    screen("server", "corescope.example", "1884", "plain", False)
    screen("region", "ito", False)
    screen("login", "obs", "pw", False)
    r = screen("on", True, True)
    assert (r.mc["feed_host"], r.mc["feed_port"], r.mc["feed_tls"]) == ("corescope.example", 1884, False)
    assert r.mc["observer_iata"] == "ITO"
    assert r.mc["feed_enabled"] is True and r.mc["observer_enabled"] is True
    assert r.restarts == 1
    assert "UNENCRYPTED" in r.shown and "PUBLIC" in r.shown
    assert "pw" not in json.dumps(r.mc)


@pytest.mark.parametrize("gap,name", [({"feed_host": ""}, "Server"),
                                      ({"observer_iata": ""}, "Region code")])
def test_turn_on_refuses_until_everything_is_set(screen, gap, name):
    r = screen("on", **{**READY, **gap})
    assert r.mc["feed_enabled"] is False and name in r.shown and "Login" in r.shown


@pytest.mark.parametrize("answer", [False, None])
def test_a_no_or_cancel_at_the_notice_changes_nothing(screen, answer):
    feed_mod.save_login("obs", "pw", path=feed_mod.login_path())
    r = screen("on", answer, **READY)
    assert r.mc["feed_enabled"] is False and r.restarts == 0


def test_turn_off_leaves_the_local_observer_on(screen):
    r = screen("off", False, **READY, feed_enabled=True)
    assert r.mc["feed_enabled"] is False and r.mc["observer_enabled"] is True


@pytest.mark.parametrize("host,port", [("mqtt://x", "1884"), ("h.example", "0"),
                                       ("h.example", "x"), ("", "1884"), ("h.example", "²")])
def test_a_bad_server_is_not_saved(screen, host, port):
    r = screen("server", host, port, **READY)
    assert r.mc["feed_host"] == "corescope.example" and "Not saved" in r.shown


@pytest.mark.parametrize("answers", [("server", None), ("server", "h", None),
                                     ("server", "h.example", "1", None), ("login", None),
                                     ("login", "u", None), ("region", None)])
def test_cancel_saves_nothing(screen, answers):
    r = screen(*answers, **READY)
    assert r.mc["feed_host"] == "corescope.example" and r.restarts == 0
    assert not feed_mod.login_path().exists()


def test_an_unreadable_config_is_never_written_over(screen):
    path = screen(**READY).path
    path.write_text("{ not json")
    m = MeshCoreDaemonMixin()
    dlg = Dialog("on")
    m.ctx = SimpleNamespace(dialog=dlg)
    m._daemon_unit_state = lambda: "active"
    m._meshcore_feed_menu()
    assert path.read_text() == "{ not json" and "nothing was changed" in "\n".join(dlg.shown)


def test_a_dead_daemon_never_shows_the_feed_as_ok(screen, monkeypatch):
    import gateway.meshcore_observer_status as st
    monkeypatch.setattr(st, "_status_path", lambda: feed_mod.login_path().with_name("absent.json"))
    assert "Feed [UNKNOWN]" in screen(**READY).shown


LIVE = dict(READY, feed_enabled=True, feed_tls=True)


@pytest.mark.parametrize("pick", [None, ("plain", None), ("plain", False)])
def test_a_live_tls_feed_goes_plain_only_after_a_yes_to_the_notice(screen, pick):
    answers = pick if isinstance(pick, tuple) else (pick,)
    r = screen("server", "corescope.example", "1884", *answers, **LIVE)
    assert r.mc["feed_tls"] is True and r.mc["feed_enabled"] is True and r.restarts == 0


def test_a_live_feed_goes_plain_after_a_yes(screen):
    r = screen("server", "corescope.example", "1884", "plain", True, False, **LIVE)
    assert r.mc["feed_tls"] is False and "UNENCRYPTED" in r.shown


def test_a_live_feed_moves_to_another_server_only_after_a_yes(screen):
    r = screen("server", "other.example", "1884", "tls", None, **LIVE)
    assert r.mc["feed_host"] == "corescope.example"


def test_picking_tls_saves_tls(screen):
    r = screen("server", "corescope.example", "8883", "tls", False, **READY)
    assert r.mc["feed_tls"] is True and r.mc["feed_port"] == 8883


def test_an_unreadable_tls_setting_cannot_be_saved_into_a_plain_live_feed(screen):
    path = screen(**LIVE).path
    doc = json.loads(path.read_text())
    doc["meshcore"]["feed_tls"] = "true"
    path.write_text(json.dumps(doc))
    r = screen("region", "KOA", False)
    assert r.mc["observer_iata"] == "KOA" and r.mc["feed_enabled"] is False


def test_a_stopped_daemon_is_not_started_by_a_save(screen):
    r = screen("region", "KOA", unit="inactive", **READY)
    assert r.mc["observer_iata"] == "KOA" and r.restarts == 0 and "not running" in r.shown
