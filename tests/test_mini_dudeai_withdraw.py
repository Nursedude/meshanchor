"""mini takes back its own proposals once their condition is long gone.

Twin of MeshForge's tests/test_mini_dudeai_dreams.py::TestWithdrawQuietProposals
(dreams.py is byte-identical in both repos).
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mini_dudeai import (  # noqa: E402
    build_brief,
    count_pending_deltas,
    resolve_delta,
    write_dreams,
)

NOW = 1_780_000_000.0
HOST = "TestBox"


def _rs(rule_id, subject, *, currently_active=False, last_fired_ts=0.0,
        fire_count=0, fire_count_24h=0, fires_window=None, last_detail=""):
    return {
        "rule_id": rule_id, "subject": subject,
        "currently_active": currently_active, "last_fired_ts": last_fired_ts,
        "fire_count": fire_count, "fire_count_24h": fire_count_24h,
        "fires_window": fires_window if fires_window is not None else [],
        "last_detail": last_detail,
    }


def _state(rules):
    return {"host": HOST, "rule_count": len(rules), "rules": rules}


# --- withdrawal: a proposal nobody reviewed, about something long gone --------
# 2026-12-24: 75 proposals sat on 8 boxes, the oldest three weeks; none of their
# conditions was still active. Only one box has a scheduled reviewer, and nothing
# ever aged out. Never HIDE a finding (several accepted ones were already clear
# when reviewed): propose it, look again on seven nights, then withdraw it.

class TestWithdrawQuietProposals:
    DAY = 86400.0
    KEY = "escalation::r_any::moc"
    RULES = {"rules": [
        {"id": "r_any", "match": {"kind": "signal_class", "class": "r"}},
        # Fed by a class its own name does not start with, as two seed rules are.
        {"id": "loud_any", "match": {"kind": "signal_class", "class": "quiet_cls"}},
        {"id": "r::x_any", "match": {"kind": "signal_class", "class": "rx"}},
    ]}

    @pytest.fixture(autouse=True)
    def _files(self, tmp_path):
        self.d = tmp_path
        self.deltas = tmp_path / "d.jsonl"
        (tmp_path / "rules.json").write_text(json.dumps(self.RULES))
        self.propose(self.KEY)

    def propose(self, key, raw_before="", **over):
        row = {"ts": NOW, "key": key, "status": "proposed", **over}
        self.deltas.write_text(raw_before + json.dumps(row) + "\n")

    def night(self, n, rules=(), history=(), rules_path="rules.json", **state):
        now = NOW + n * self.DAY
        st = {**_state(rules or {}), "rules": rules if rules is None else dict(rules),
              "rule_count": 3, "error_count": 0,
              "last_tick_ts": now - 20, **state}
        (self.d / "s.json").write_text(json.dumps(st))
        (self.d / "h.jsonl").write_text(
            "".join(json.dumps(h) + "\n" for h in history))
        return write_dreams(
            str(self.d / "s.json"), str(self.d / "h.jsonl"), str(self.deltas),
            str(self.d / "n.md"), now_ts=now,
            rules_path=str(self.d / rules_path) if rules_path else None)

    def row(self):
        return [json.loads(l) for l in self.deltas.read_text().splitlines()
                if l.startswith("{")][-1]

    def test_withdrawn_on_the_seventh_quiet_night_not_the_sixth(self):
        for n in range(1, 7):
            assert self.night(n)["withdrawn"] == 0
        assert self.row()["status"] == "proposed"
        assert self.night(7)["withdrawn"] == 1
        r = self.row()
        assert r["status"] == "withdrawn" and "7 nightly looks" in r["resolved_note"]
        assert r["resolved_ts"] == NOW + 7 * self.DAY
        assert count_pending_deltas(str(self.deltas)) == 0

    def test_hourly_passes_are_one_look_a_night(self):
        for h in range(1, 48):
            self.night(h / 24)
        assert self.row()["quiet_looks"] == 2

    def test_a_clock_step_is_one_look_not_a_week(self):
        self.night(60)
        assert self.row()["quiet_looks"] == 1

    def test_a_clock_going_backwards_counts_nothing(self):
        for i in range(12):
            self.night(-i / 1000)
        assert self.row()["status"] == "proposed" and not self.row().get("quiet_looks")
        self.night(1)
        assert self.row()["quiet_looks"] == 1

    def test_a_rule_that_names_no_class_waits_while_any_detector_is_blind(self):
        (self.d / "rules.json").write_text(json.dumps(
            {"rules": [{"id": "r_any", "match": {"kind": "signal_class"}}]}))
        self.night(1, rules={"b": _rs("detector_blind_any", "zz", currently_active=True)})
        assert "quiet_looks" not in self.row()
        self.night(2)
        assert self.row()["quiet_looks"] == 1

    def test_a_key_two_rules_could_own_waits_for_a_person(self):
        (self.d / "rules.json").write_text(json.dumps(
            {"rules": [{"id": "r", "match": {}}, {"id": "r::x", "match": {}}]}))
        self.propose("escalation::r::x::moc")
        self.night(1)
        assert "quiet_looks" not in self.row()

    def test_a_verdict_is_refused_not_lost_when_the_file_is_locked(
            self, monkeypatch, capsys):
        import fcntl
        from mini_dudeai.dreams import main
        monkeypatch.setattr("mini_dudeai.history._LOCK_RETRY_DELAY_S", 0)
        before = self.deltas.read_text()
        with open(str(self.deltas) + ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rc = main(["--path", str(self.deltas), "--resolve", self.KEY,
                       "--status", "ratified"])
        assert rc == 2 and "run it again" in capsys.readouterr().err
        assert self.deltas.read_text() == before

    def test_a_blind_week_counts_nothing(self):
        for blind in ({"error_count": 1}, {"error_count": None},
                      {"last_tick_ts": NOW}, {"last_tick_ts": None},
                      {"last_tick_ts": True}, {"last_tick_ts": NOW * 2},
                      {"rule_count": 0}, {"rules": None},
                      {"rules_path": None}, {"rules_path": "absent.json"}):
            for n in range(1, 10):
                self.night(n, **blind)
            assert "quiet_looks" not in self.row(), blind

    def test_one_seeing_night_after_a_blind_week_is_one_look(self):
        for n in range(1, 9):
            self.night(n, error_count=1)
        self.night(9)
        assert self.row()["quiet_looks"] == 1

    @pytest.mark.parametrize("live", [{"currently_active": True},
                                      {"pending_since_ts": NOW}])
    def test_a_condition_that_is_there_starts_the_count_over(self, live):
        for n in range(1, 7):
            self.night(n)
        self.night(7, rules={"x": {**_rs("r_any", "moc"), **live}})
        assert self.row()["quiet_looks"] == 0
        self.night(8)
        assert self.row()["quiet_looks"] == 1

    @pytest.mark.parametrize("seen", ["state", "history"])
    def test_a_sighting_between_two_looks_starts_the_count_over(self, seen):
        for n in range(1, 7):
            self.night(n)
        ts = NOW + 6.5 * self.DAY
        if seen == "state":
            self.night(7, rules={"x": _rs("r_any", "moc", last_fired_ts=ts)})
        else:
            self.night(7, history=[{"ts": ts, "rule_id": "r_any", "subject": "moc",
                                    "transition": "edge_down_suppressed"}])
        assert self.row()["quiet_looks"] == 0

    @pytest.mark.parametrize("flag", [{"currently_active": True},
                                      {"pending_since_ts": NOW}])
    def test_a_blind_detector_holds_the_rules_it_feeds_and_no_others(self, flag):
        blind = {"b": {**_rs("detector_blind_any", "quiet_cls"), **flag}}
        self.propose("escalation::loud_any::cron")
        self.night(1, rules=blind)
        assert "quiet_looks" not in self.row()
        self.propose(self.KEY)
        self.night(1, rules=blind)
        assert self.row()["quiet_looks"] == 1

    def test_keys_mini_cannot_read_wait_for_a_person(self):
        for key in ("detector_error::x", "novel::r_any::moc",
                    "escalation::retired_any::moc", "escalation"):
            self.propose(key)
            self.night(1)
            assert "quiet_looks" not in self.row(), key

    def test_a_rule_id_or_subject_with_colons_is_matched_whole(self):
        self.propose("escalation::r::x_any::a::b")
        self.night(1, rules={"x": _rs("r::x_any", "a::b", currently_active=True)})
        assert self.row()["quiet_looks"] == 0
        self.night(2)
        assert self.row()["quiet_looks"] == 1

    def test_a_verdict_is_never_touched_nor_any_other_line(self):
        before = (json.dumps({"key": self.KEY, "ts": 1, "status": "ratified"})
                  + '\n{"key": "k",  "status": "rejected"}\nnot json\n[1]\n')
        self.propose(self.KEY, raw_before=before.replace("[1]\n", ""))
        for n in range(1, 8):
            self.night(n)
        assert self.row()["status"] == "withdrawn"
        assert self.deltas.read_text().startswith(before.replace("[1]\n", ""))

    def test_a_proposal_without_a_date_is_left_alone(self):
        self.propose(self.KEY, ts=None)
        assert self.night(1)["withdraw_error"] is None
        assert "quiet_looks" not in self.row()

    def test_a_locked_file_is_left_and_said_so(self, monkeypatch):
        import fcntl
        monkeypatch.setattr("mini_dudeai.history._LOCK_RETRY_DELAY_S", 0)
        before = self.deltas.read_text()
        with open(str(self.deltas) + ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            s = self.night(1)
        assert "locked" in s["withdraw_error"]
        assert self.deltas.read_text() == before

    @pytest.mark.parametrize("who", ["withdraw", "resolve"])
    def test_both_rewriters_hold_the_lock_while_they_write(self, who, monkeypatch):
        import fcntl
        from mini_dudeai import dreams
        real, held = dreams.atomic_write_text, []

        def spy(path, text):
            if path == str(self.deltas):
                with open(path + ".lock", "w") as f:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held.append(False)
                    except OSError:
                        held.append(True)
            return real(path, text)

        monkeypatch.setattr(dreams, "atomic_write_text", spy)
        if who == "withdraw":
            self.night(1)
        else:
            assert resolve_delta(str(self.deltas), self.KEY, "rejected")
        assert held == [True]

    def test_it_comes_back_at_once_if_the_condition_does(self):
        self.propose("persistent_active::r_any::moc")
        for n in range(1, 8):
            self.night(n)
        s = self.night(7.1, rules={"x": _rs("r_any", "moc", currently_active=True,
                                            last_fired_ts=NOW + 7 * self.DAY)})
        assert s["appended"] == 1 and count_pending_deltas(str(self.deltas)) == 1

    def test_the_brief_says_no_one_judged_them(self):
        from mini_dudeai.dreams import proposal_track_record
        for n in range(1, 8):
            self.night(n)
        tr = proposal_track_record(str(self.deltas))
        assert tr["withdrawn"] == 1 and tr["rejected"] == 0
        text = build_brief(_state({}), [], NOW, delta_track_record=tr)
        assert "1 withdrawn unreviewed" in text

    def test_the_dream_command_hands_over_its_rules_file(self):
        """Without rules_path nothing is ever counted, and nothing would say so."""
        import inspect
        from mini_dudeai import daemon
        assert "rules_path=engine.rules_path" in inspect.getsource(daemon.main)


def test_every_rule_in_this_repos_seed_can_be_looked_at(tmp_path):
    """A rule the judge cannot place would keep its proposals for good."""
    from mini_dudeai.dreams import _look
    seed = json.loads((Path(__file__).parent.parent
                       / "configs/mini_dudeai_rules.ma_noc.json").read_text())
    state = {"rules": {}, "last_tick_ts": NOW, "error_count": 0, "rule_count": 1}
    judge = _look(state, [], seed, NOW)
    ids = [r["id"] for r in seed["rules"]]
    assert ids
    assert [i for i in ids if judge(f"escalation::{i}::x", NOW - 1) is not True] == []
