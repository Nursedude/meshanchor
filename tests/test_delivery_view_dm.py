"""BIC-2 MA slice 1b — the Delivery screen's reply-DM section (seam 4).

Read over HTTP from the local map like every other leg. Per-reply status is
shown, never averaged; an unreadable source is UNKNOWN, never "no replies";
a reply with no outcome recorded says UNKNOWN in its own words.
"""
import pytest

from tests.test_delivery_view import NOW, _queue, _snap
from utils import delivery_view as dv

TITLE = "MeshCore reply DMs"


def _row(status, contact="p3", origin="moc3", age=60.0, **kw):
    r = {"id": 1, "ts_accepted": NOW - age, "ts_aired": NOW - age, "contact": contact, "origin": origin,
         "window_s": 6.0, "status": status, "reason": "", "elapsed_s": None,
         "ts_outcome": None}
    r.update(kw)
    return r


def _view(tmp_path, dm=None, dm_down=False, organ="ok"):
    def f(url):
        if url.endswith("/dm_delivery"):
            if dm_down:
                raise OSError("connection refused")
            return dm
        return _snap() if url.endswith("/delivery") else _queue()
    return dv.gather(home=str(tmp_path), now=NOW,
                     unit_resolver=lambda u: (organ if u == dv.DAEMON_UNIT
                                              else "absent", None),
                     unit_enabled_fn=lambda u: True, fetcher=f)


def _leg(view):
    (leg,) = [lg for lg in view.legs if lg.title.startswith(TITLE)]
    return leg


def _doc(*rows):
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"state": "ok", "rows": list(rows), "counts": counts, "grace_s": 30.0,
            "ring_cap": 500, "generated_ts": NOW}


class TestDmSection:
    def test_each_reply_shows_its_own_outcome(self, tmp_path):
        v = _view(tmp_path, _doc(
            _row("delivered", elapsed_s=0.5),
            _row("no_receipt", contact="kiai"),
            _row("unknown", contact="lehua")))
        text = dv.render(v)
        leg = _leg(v)
        assert leg.status == dv.OK
        lines = "\n".join(leg.lines)
        assert "p3" in lines and "delivered" in lines and "0.5s" in lines
        assert "kiai" in lines and "may still have arrived" in lines
        assert "lehua" in lines and "no outcome recorded" in lines
        assert TITLE in text

    def test_map_not_answering_is_unknown_never_no_replies(self, tmp_path):
        v = _view(tmp_path, dm_down=True)
        leg = _leg(v)
        assert leg.status == dv.UNKNOWN
        assert "none recorded" not in dv.render(v)
        assert v.headline().startswith("UNKNOWN")

    def test_a_doc_without_rows_is_unknown_not_empty(self, tmp_path):
        assert _leg(_view(tmp_path, {"counts": {}})).status == dv.UNKNOWN

    def test_no_replies_yet_says_so_and_leaves_the_headline_alone(
            self, tmp_path):
        v = _view(tmp_path, _doc())
        leg = _leg(v)
        assert leg.status == dv.OK
        assert any("none recorded" in ln for ln in leg.lines)
        assert v.headline().startswith("Messages are arriving")

    def test_outcomes_count_but_never_raise_an_alarm(self, tmp_path):
        # observe before alarm: refusals are shown, not judged (no soak yet)
        v = _view(tmp_path, _doc(_row("refused", reason="ERR_CODE_TABLE_FULL"),
                                 _row("no_contact")))
        leg = _leg(v)
        assert not leg.failing
        assert any("refused 1" in ln and "no contact 1" in ln
                   for ln in leg.lines), leg.lines

    def test_the_list_is_bounded(self, tmp_path):
        rows = [_row("delivered", contact=f"c{i}") for i in range(40)]
        leg = _leg(_view(tmp_path, _doc(*rows)))
        assert sum(1 for ln in leg.lines if " c" in ln and "delivered" in ln) \
            == dv.DM_ROWS_SHOWN
        assert any("40 recorded" in ln for ln in leg.lines)


def test_every_store_status_has_screen_words():
    # hfm #7: a new outcome word must fail HERE, not render "not understood"
    from gateway.dm_delivery import STATUSES
    assert set(dv._DM_WORDS) == set(STATUSES)


# ── review r2 folds ──

class TestR2Leg:
    def test_mesh_authored_controls_never_reach_the_screen(self, tmp_path):
        # I1: render() goes into dialog argv — a NUL made it unrenderable
        v = _view(tmp_path, _doc(_row("no_contact", contact="a\x00b\x1b[2J",
                                      origin="x\x1b(0")))
        text = dv.render(v)
        assert "\x00" not in text and "\x1b" not in text

    def test_no_writer_is_inert_and_says_not_observed(self, tmp_path):
        v = _view(tmp_path, {"state": "no_writer", "reason": "no file"})
        leg = _leg(v)
        assert leg.status == dv.INERT and "NOT observed" in leg.why
        assert "none recorded" not in dv.render(v)

    def test_non_dict_rows_are_unknown_not_empty(self, tmp_path):
        # N7
        assert _leg(_view(tmp_path, {"state": "ok", "rows": [1, 2]})).status \
            == dv.UNKNOWN

    def test_an_absurd_timestamp_does_not_cost_the_screen(self, tmp_path):
        # N7
        leg = _leg(_view(tmp_path, _doc(_row("delivered", age=-1e30))))
        assert leg.status == dv.OK

    def test_open_and_unknown_rows_never_raise_an_alarm(self, tmp_path):
        # m21: shown, never judged — no soak baseline yet
        v = _view(tmp_path, _doc(*[_row(s) for s in (
            "unknown", "no_receipt", "not_sent", "send_error", "refused")]))
        assert not _leg(v).failing
        assert v.headline().startswith("Messages are arriving")

    def test_reason_shown_only_where_it_is_a_word_not_text(self, tmp_path):
        # m28
        leg = _leg(_view(tmp_path, _doc(
            _row("delivered", reason="SHOULD-NOT-SHOW"),
            _row("send_error", contact="k", reason="TimeoutError"))))
        lines = "\n".join(leg.lines)
        assert "SHOULD-NOT-SHOW" not in lines and "TimeoutError" in lines


class TestR3Pins:
    def test_an_odd_status_never_reaches_the_screen_raw(self, tmp_path):
        # m35
        text = dv.render(_view(tmp_path, _doc(_row("\x1b[2Jodd"))))
        assert "\x1b" not in text

    def test_odd_count_values_never_reach_the_screen_raw(self, tmp_path):
        doc = _doc(_row("delivered"))
        doc["counts"] = {"delivered": "\x1b[2J"}
        assert "\x1b" not in dv.render(_view(tmp_path, doc))


def test_the_route_has_its_own_metrics_label():
    # m37: a stable route, not bucketed into "other"
    from utils.map_http_handler import MapRequestHandler
    assert MapRequestHandler._endpoint_label(
        "/api/gateway/dm_delivery") == "/api/gateway/dm_delivery"


class TestR4Leg:
    def test_an_unknown_status_says_not_understood(self, tmp_path):
        # m42
        leg = _leg(_view(tmp_path, _doc(_row("teleported"))))
        line = [ln for ln in leg.lines if "teleported" in ln][0]
        assert "not understood" in line and "delivered" not in line

    def test_a_served_reason_is_sanitised_by_the_view(self, tmp_path):
        # m44: the view never trusts the server's sanitising
        text = dv.render(_view(tmp_path, _doc(_row("refused", reason="a\x1bb"))))
        assert "\x1b" not in text

    @pytest.mark.parametrize("ts", [float("nan"), float("inf")])
    def test_a_non_finite_timestamp_does_not_cost_the_screen(self, tmp_path, ts):
        v = _view(tmp_path, _doc(_row("delivered", ts_accepted=ts)))
        dv.render(v)                       # must not raise
        assert _leg(v).status == dv.OK

    @pytest.mark.parametrize("doc", [{"rows": []}, {"state": "odd", "rows": []}])
    def test_a_doc_without_state_ok_is_unknown(self, tmp_path, doc):
        assert _leg(_view(tmp_path, doc)).status == dv.UNKNOWN

    def test_counts_for_statuses_the_screen_does_not_know_are_not_dropped(
            self, tmp_path):
        doc = _doc(_row("delivered"))
        doc["counts"] = {"delivered": 1, "teleported": 2}
        leg = _leg(_view(tmp_path, doc))
        assert any("other 2" in ln for ln in leg.lines), leg.lines


class TestR5Leg:
    def test_a_non_string_status_never_costs_the_screen(self, tmp_path):
        # m27
        doc = _doc(_row("delivered"))
        doc["rows"][0]["status"] = ["odd"]
        assert _leg(_view(tmp_path, doc)).status == dv.OK

    def test_a_non_int_unknown_count_never_costs_the_screen(self, tmp_path):
        # m69
        doc = _doc(_row("delivered"))
        doc["counts"] = {"delivered": 1, "teleported": "2"}
        assert _leg(_view(tmp_path, doc)).status == dv.OK

    def test_a_huge_number_never_costs_the_screen(self, tmp_path):
        # r5 nit 6
        v = _view(tmp_path, _doc(_row("delivered", ts_accepted=10**400,
                                      elapsed_s=10**400)))
        dv.render(v)

    def test_a_500_reason_is_sanitised(self, tmp_path):
        # r5 nit 7
        doc = {"error": "dm_delivery_unavailable", "reason": "a\x1b[2Jb"}
        assert "\x1b" not in dv.render(_view(tmp_path, doc))


# ── BIC-2 MA 1c


class TestR1cView:
    def test_ambiguous_has_its_own_words(self, tmp_path):
        lines = "\n".join(_leg(_view(tmp_path, _doc(
            _row("ambiguous", contact="base")))).lines)
        assert "matched more than one contact — not sent" in lines

    def test_a_resolved_row_shows_whom_it_reached(self, tmp_path):
        lines = "\n".join(_leg(_view(tmp_path, _doc(_row(
            "delivered", contact="base", resolved_name="Base Uno",
            resolved_pk="aabbccdd", elapsed_s=0.5)))).lines)
        assert 'base → "Base Uno" (aabbccdd) ← moc3' in lines

    def test_an_unresolved_or_old_row_shows_the_query_alone(self, tmp_path):
        lines = _leg(_view(tmp_path, _doc(
            # the store's shape for "resolved to nobody" is None (review r1 #1)
            _row("no_contact", contact="nobody", resolved_name=None,
                 resolved_pk=None),
            _row("delivered", contact="p4", resolved_name=None,
                 resolved_pk=None)))).lines
        joined = "\n".join(lines)
        assert "nobody ← moc3" in joined and "p4 ← moc3" in joined
        assert "→" not in joined

    def test_r7_nit_a_row_with_no_status_is_not_understood(self, tmp_path):
        r = _row("delivered")
        del r["status"]
        doc = _doc(_row("delivered"))
        doc["rows"] = [r]
        lines = "\n".join(_leg(_view(tmp_path, doc)).lines)
        assert "no status — not understood" in lines
        assert "UNKNOWN — no outcome recorded" not in lines


    def test_a_nameless_resolution_shows_the_id(self, tmp_path):
        lines = "\n".join(_leg(_view(tmp_path, _doc(_row(
            "delivered", contact="7eb0fa", resolved_name="",
            resolved_pk="7eb0fa28")))).lines)
        assert "7eb0fa → (7eb0fa28) ← moc3" in lines
