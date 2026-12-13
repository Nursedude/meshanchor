"""BIC-2 MA 1d — a reply notice goes ONLY to the requester (operator grilling
12-12 Q1–Q8, `.claude/plans/bic2_ma_1d_requester_only_notices_2026_12_12.md`).

The 1c END drill put every request AND notice on moc's public Meshtastic
channel: the RNS ingress bridged each "@contact" request as chatter as well
as a DM (Q1), and the notice fanned out MC→Mesh + MC→RNS to the static
default destinations (Q2). The requester was unverified and was served (Q7).
"""
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway import dm_notice_router as dnr
from gateway.dm_delivery import NOTICE_STATES, DmDeliveryStore
from gateway.meshcore_bridge_mixin import MeshCoreBridgeMixin

COLUMBA = "872ea45d" + "0" * 24          # a 32-hex LXMF source
MOC_GW = "3dfbdb5d" + "1" * 24


# ── the store: the notice is its own leg (Q5/Q6) ──

@pytest.fixture
def store(tmp_path):
    return DmDeliveryStore(db_path=tmp_path / "delivery_counters.db")


class TestStoreNoticeLeg:
    def test_a_new_row_has_no_notice_recorded(self, store):
        store.accept("p4", "872e", ts=1.0)
        (row,) = store.recent(now=2.0)
        assert (row["notice"], row["notice_reason"]) == (None, None)

    def test_notice_state_and_reason_are_kept(self, store):
        rid = store.record("p4", "872e", "delivered", ts=1.0)
        store.notice(rid, "undeliverable", reason="requester identity unknown")
        (row,) = store.recent(now=2.0)
        assert row["notice"] == "undeliverable"
        assert row["notice_reason"] == "requester identity unknown"
        assert row["status"] == "delivered"      # the DM leg is untouched

    def test_a_receipt_overwrites_sent(self, store):
        rid = store.record("p4", "872e", "delivered", ts=1.0)
        store.notice(rid, "sent")
        store.notice(rid, "delivered")
        assert store.recent(now=2.0)[0]["notice"] == "delivered"

    def test_unknown_state_is_refused_loudly(self, store):
        rid = store.record("p4", "872e", "delivered", ts=1.0)
        with pytest.raises(ValueError):
            store.notice(rid, "broadcast")

    def test_a_missing_row_raises(self, store):
        with pytest.raises(LookupError):
            store.notice(999, "held")

    def test_the_vocabulary(self):
        assert NOTICE_STATES == {"sent", "delivered", "failed",
                                 "undeliverable", "held"}


class TestStoreUpgrade:
    OLD = ("CREATE TABLE dm_outcomes (id INTEGER PRIMARY KEY AUTOINCREMENT,"
           " ts_accepted REAL NOT NULL, ts_aired REAL,"
           " contact TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',"
           " window_s REAL, outcome TEXT, reason TEXT NOT NULL DEFAULT '',"
           " elapsed_s REAL, ts_outcome REAL, resolved_name TEXT,"
           " resolved_pk TEXT)")

    def _old_db(self, tmp_path):
        import sqlite3
        db = tmp_path / "delivery_counters.db"
        c = sqlite3.connect(db)
        c.execute(self.OLD)
        c.execute("CREATE TABLE dm_meta (key TEXT PRIMARY KEY, value REAL NOT NULL)")
        c.execute("INSERT INTO dm_meta VALUES ('writer_started_ts', 1.0)")
        c.execute("INSERT INTO dm_outcomes(ts_accepted, contact, origin, outcome)"
                  " VALUES (1.0, 'p4', 'moc3', 'delivered')")
        c.commit()
        c.close()
        return db

    def test_reader_on_a_pre_1d_table_reads_not_recorded(self, tmp_path):
        db = self._old_db(tmp_path)
        (row,) = DmDeliveryStore(db_path=db, writer=False).recent(now=2.0)
        assert (row["notice"], row["notice_reason"]) == (None, None)

    def test_writer_upgrades_in_place(self, tmp_path):
        db = self._old_db(tmp_path)
        w = DmDeliveryStore(db_path=db)
        w.notice(1, "held", reason="x")
        assert w.recent(now=2.0)[0]["notice"] == "held"


# ── the pure route decision (Q2/Q3/Q4) ──

class TestNoticeRoute:
    def test_a_direct_rns_requester_gets_a_direct_lxmf(self):
        assert dnr.notice_route({"leg": "rns", "lxmf": COLUMBA,
                                 "relayed": False}) == ("lxmf", COLUMBA)

    def test_a_relayed_requester_is_held(self):
        kind, why = dnr.notice_route({"leg": "rns", "lxmf": MOC_GW,
                                      "relayed": True, "via": "meshtastic"})
        assert kind == "held"
        assert why == dnr.HELD_REASON
        # origin mesh not known → never claims Meshtastic (r3 N4)
        assert dnr.notice_route({"leg": "rns", "lxmf": MOC_GW,
                                 "relayed": True, "via": "relay"}) == (
            "held", dnr.HELD_RELAY_REASON)

    def test_a_local_meshtastic_requester_is_held(self):
        assert dnr.notice_route({"leg": "meshtastic", "lxmf": None,
                                 "relayed": False})[0] == "held"

    @pytest.mark.parametrize("req", [
        None, {}, "x", {"leg": "rns", "lxmf": None, "relayed": False},
        {"leg": "rns", "lxmf": "872ea45d", "relayed": False},     # 8 hex
        {"leg": "rns", "lxmf": "zz" * 16, "relayed": False},
        {"leg": None, "lxmf": COLUMBA, "relayed": False},
    ])
    def test_anything_else_is_undeliverable_never_a_broadcast(self, req):
        # never an LXMF send; a malformed requester fails CLOSED (r4 N3)
        assert dnr.notice_route(req)[0] in ("undeliverable", "held")


# ── the bridge leg: Q7 refusal + requester on the ctx ──

class _Host(MeshCoreBridgeMixin):
    from gateway.bridge_send_mixin import BridgeSendMixin as _BSM
    _leg_source = staticmethod(_BSM._leg_source)

    def __init__(self, dm_replies_enabled=True):
        self.config = SimpleNamespace(
            meshcore=SimpleNamespace(dm_replies_enabled=dm_replies_enabled,
                                     bridge_target_channel=1),
            meshtastic_reemit=None)
        self.stats = {'errors': 0}
        self._stats_lock = threading.Lock()
        self.health = MagicMock()
        self._meshcore_handler = MagicMock()
        self._meshcore_handler.send_text = MagicMock(return_value=True)

    def _requeue_failed_message(self, msg, dest):
        return False


def _rns(content, source=COLUMBA, verified=True):
    """The BridgedMessage shape _on_lxmf_receive builds."""
    return SimpleNamespace(source_network="rns", source_id=source,
                           destination_id=None, content=content,
                           is_broadcast=False, via_internet=False,
                           metadata={"source_verified": verified,
                                     "lxmf_field_keys": ()})


class TestQ7UnverifiedIsRefusedBeforeTx:
    def test_no_dm_goes_out(self):
        h = _Host()
        h._process_bridge_to_meshcore(_rns("@7eb0fa drill", verified=False))
        h._meshcore_handler.send_text.assert_not_called()

    def test_the_refusal_leaves_a_row_and_a_counter(self):
        h = _Host()
        h._process_bridge_to_meshcore(_rns("@7eb0fa drill", verified=False))
        h._meshcore_handler.record_dm_refusal.assert_called_once()
        (ctx, outcome, reason), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert (outcome, reason) == ("not_sent", "unverified sender")
        assert ctx["contact"] == "7eb0fa"
        assert h.stats["meshcore_dm_refused_unverified"] == 1

    def test_a_missing_verification_mark_is_unverified(self):
        msg = _rns("@7eb0fa drill")
        msg.metadata = {}
        h = _Host()
        h._process_bridge_to_meshcore(msg)
        h._meshcore_handler.send_text.assert_not_called()

    def test_a_verified_sender_is_served_and_named_on_the_ctx(self):
        h = _Host()
        h._process_bridge_to_meshcore(_rns("@7eb0fa drill"))
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"] == {
            "leg": "rns", "lxmf": COLUMBA, "relayed": False, "via": None}

    def test_a_request_relayed_by_a_gateway_is_marked_relayed(self):
        h = _Host()
        h._process_bridge_to_meshcore(
            _rns("[meshtastic ch2:!abc123] @7eb0fa hi", source=MOC_GW))
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"]["relayed"] is True

    def test_a_local_meshtastic_request_is_not_held_to_q7(self):
        h = _Host()
        msg = SimpleNamespace(source_network="meshtastic",
                              source_address="!abc", content="@7eb0fa hi",
                              is_broadcast=True, metadata={},
                              via_internet=False)
        h._process_bridge_to_meshcore(msg)
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"]["leg"] == "meshtastic"


# ── Q1: the RNS ingress consumes an @-request (no chatter leg) ──

class TestQ1ConsumedByTheDmLeg:
    @pytest.mark.parametrize("verified", [True, False])
    def test_an_at_request_is_consumed(self, verified):
        assert _Host()._consumed_by_dm_leg(_rns("@7eb0fa x", verified=verified))

    @pytest.mark.parametrize("content", [
        "plain chatter", "[MC:p4] @7eb0fa echo", "@!b29fa244 node id", ""])
    def test_everything_else_still_bridges(self, content):
        assert not _Host()._consumed_by_dm_leg(_rns(content))

    def test_kill_switch_restores_chatter(self):
        assert not _Host(dm_replies_enabled=False)._consumed_by_dm_leg(
            _rns("@7eb0fa x"))

    def test_no_meshcore_handler_means_not_consumed(self):
        h = _Host()
        h._meshcore_handler = None
        assert not h._consumed_by_dm_leg(_rns("@7eb0fa x"))

    def test_the_dequeue_skips_the_mesh_leg_but_still_fans_to_meshcore(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h.meshtastic_path_available = MagicMock(return_value=True)
        h._process_rns_to_mesh = MagicMock()
        h._fan_out_to_meshcore = MagicMock()
        msg = _rns("@7eb0fa x")
        RNSMeshtasticBridge._dispatch_rns_dequeued(h, msg)
        h._process_rns_to_mesh.assert_not_called()
        h._fan_out_to_meshcore.assert_called_once_with(msg)
        assert h.stats["rns_to_mesh_dm_consumed"] == 1

    def test_the_dequeue_still_bridges_chatter(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h.meshtastic_path_available = MagicMock(return_value=True)
        h._process_rns_to_mesh = MagicMock()
        h._fan_out_to_meshcore = MagicMock()
        msg = _rns("hello all")
        RNSMeshtasticBridge._dispatch_rns_dequeued(h, msg)
        h._process_rns_to_mesh.assert_called_once_with(msg)
        h._fan_out_to_meshcore.assert_called_once_with(msg)


# ── Q2: a notice never fans out ──

def _notice(requester, row=7):
    from gateway.canonical_message import CanonicalMessage, Protocol
    n = CanonicalMessage(content="✓ p4 received the reply from 872e",
                         source_address="reply",
                         source_network=Protocol.MESHCORE.value,
                         is_broadcast=False)
    n.metadata['dm_reply_notice'] = {"contact": "7eb0fa", "origin": "?872e",
                                     "requester": requester}
    n.metadata['dm_notice_row'] = row
    return n


class TestQ2NoticeNeverFansOut:
    def test_no_mesh_and_no_static_rns_destination(self):
        h = _Host()
        # a host whose fall-through WOULD send (r3 N1: without these the
        # pin passed on an AttributeError inside the method's own try)
        h.config.meshtastic = SimpleNamespace(channel=0)
        h.config.rns = SimpleNamespace(get_lxmf_destinations=lambda: [MOC_GW])
        h.config.load_error = None
        h._connected_rns = True
        h._lxmf_source = object()
        h.health.get_subsystem_state = MagicMock(return_value="connected")
        h.meshtastic_path_available = MagicMock(return_value=True)
        h.send_to_meshtastic = MagicMock(return_value=True)
        h.send_to_rns = MagicMock(return_value=True)
        h._mc2r_attempted = MagicMock()
        h._route_dm_notice = MagicMock()
        n = _notice({"leg": "rns", "lxmf": COLUMBA, "relayed": False})
        h._process_meshcore_to_bridge(n)
        h.send_to_meshtastic.assert_not_called()
        h.send_to_rns.assert_not_called()
        h._route_dm_notice.assert_called_once_with(n)


# ── the router (Q2/Q3/Q4/Q6) ──

class _FakeRNS:
    def __init__(self, path=True, identity=True):
        self.path = path
        self.identity = identity
        self.requests = []
        outer = self

        class Transport:
            @staticmethod
            def has_path(h):
                return outer.path

            @staticmethod
            def request_path(h):
                outer.requests.append(h)

        class Identity:
            @staticmethod
            def recall(h):
                return object() if outer.identity else None

        class Destination:
            OUT, SINGLE = "out", "single"

            def __init__(self, ident, *a):
                self.ident = ident
                self.args = a

        self.Transport, self.Identity, self.Destination = (
            Transport, Identity, Destination)


class _FakeLXMF:
    def __init__(self):
        self.sent = []
        outer = self

        class LXMessage:
            DIRECT = "direct"

            def __init__(self, dest, src, content, title, desired_method=None):
                self.dest, self.content = dest, content
                self.desired_method = desired_method
                self.cbs = {}
                outer.sent.append(self)

            def register_delivery_callback(self, cb):
                self.cbs["delivered"] = cb

            def register_failed_callback(self, cb):
                self.cbs["failed"] = cb

        self.LXMessage = LXMessage


class _Router(dnr.DmNoticeRouterMixin):
    def __init__(self):
        self.stats = {}
        self._stats_lock = threading.Lock()
        self._meshcore_handler = MagicMock()
        self._lxmf_router = MagicMock()
        self._lxmf_source = object()
        self._connected_rns = True


@pytest.fixture
def router(monkeypatch):
    rns, lxmf = _FakeRNS(), _FakeLXMF()
    monkeypatch.setattr(dnr, "_rns_modules", lambda: (rns, lxmf))
    monkeypatch.setattr(dnr, "assert_rns_tx_allowed", lambda **k: None)
    clock = {"t": 100.0}
    monkeypatch.setattr(dnr, "_mono", lambda: clock["t"])
    r = _Router()
    return SimpleNamespace(r=r, rns=rns, lxmf=lxmf, clock=clock)


def _notes(r):
    return [c.args for c in r._meshcore_handler.note_dm_notice.call_args_list]


class TestRouterDirect:
    def test_one_lxmf_to_the_requester_only(self, router):
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        (lxm,) = router.lxmf.sent
        assert lxm.desired_method == "direct"
        assert lxm.content.startswith("[MC:reply] ✓ p4")
        router.r._lxmf_router.handle_outbound.assert_called_once_with(lxm)
        assert _notes(router.r) == [(7, "sent", "")]

    def test_the_receipt_sets_the_notice_state(self, router):
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        (lxm,) = router.lxmf.sent
        lxm.cbs["delivered"](None)
        assert _notes(router.r)[-1] == (7, "delivered", "")
        lxm.cbs["failed"](None)
        assert _notes(router.r)[-1] == (7, "failed", "lxmf delivery failed")

    def test_unknown_identity_requests_a_path_then_waits(self, router):
        router.rns.path = False
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert router.lxmf.sent == []
        assert len(router.rns.requests) == 1
        router.clock["t"] += 30
        router.r._drain_dm_notices()
        assert len(router.rns.requests) == 1          # asked once, not hammered
        router.rns.path = True
        router.r._drain_dm_notices()
        assert len(router.lxmf.sent) == 1
        assert _notes(router.r) == [(7, "sent", "")]

    def test_still_unknown_past_the_bound_is_undeliverable(self, router):
        router.rns.path = False
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        router.clock["t"] += dnr.NOTICE_PATH_WAIT_S + 0.1
        router.r._drain_dm_notices()
        assert router.lxmf.sent == []
        assert _notes(router.r) == [
            (7, "undeliverable", "no path to the requester")]   # r2 N7
        assert router.r.stats["meshcore_dm_notice_undeliverable"] == 1
        router.r._drain_dm_notices()                  # once, not again
        assert len(_notes(router.r)) == 1

    def test_path_but_no_identity_keeps_waiting(self, router):
        router.rns.identity = False
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert router.lxmf.sent == []
        assert _notes(router.r) == []

    def test_the_pending_list_is_bounded(self, router):
        router.rns.path = False
        # one row each: notices on ONE row supersede each other (r1 #5)
        for i in range(dnr.NOTICE_PENDING_MAX + 1):
            router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                               "relayed": False}, row=i))
        assert _notes(router.r)[-1] == (dnr.NOTICE_PENDING_MAX,
                                        "undeliverable", "notice backlog full")

    def test_a_send_that_raises_is_failed_and_witnessed(self, router):
        router.r._lxmf_router.handle_outbound.side_effect = OSError("x")
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert _notes(router.r) == [(7, "sent", ""), (7, "failed", "OSError")]
        assert router.r.stats["meshcore_dm_notice_send_error"] == 1

    def test_a_receipt_during_the_handoff_is_not_overwritten(self, router):
        def fast_receipt(lxm):
            lxm.cbs["delivered"](None)       # LXMF thread beats the return
        router.r._lxmf_router.handle_outbound.side_effect = fast_receipt
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert _notes(router.r)[-1] == (7, "delivered", "")


class TestRouterHeldAndUndeliverable:
    def test_relayed_is_held_never_sent(self, router):
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": MOC_GW,
                                           "relayed": True}))
        assert router.lxmf.sent == []
        assert _notes(router.r) == [(7, "held", dnr.HELD_RELAY_REASON)]
        assert router.r.stats["meshcore_dm_notice_held"] == 1

    def test_no_requester_is_undeliverable(self, router):
        router.r._route_dm_notice(_notice(None))
        assert router.lxmf.sent == []
        assert _notes(router.r)[0][1] == "undeliverable"


# ── the handler: the row id rides beside, never inside, the ctx metadata ──

class TestHandlerSide:
    def _handler(self):
        from gateway.meshcore_dm_ack_mixin import MeshCoreDmAckMixin
        from queue import Queue

        class H(MeshCoreDmAckMixin):
            pass
        h = H()
        h.stats, h._stats_lock = {}, threading.Lock()
        h._message_queue, h._message_callback = Queue(), None
        h._dm_store = MagicMock()
        return h

    def test_the_notice_carries_its_row(self):
        h = self._handler()
        h._emit_dm_notice("✓ p4 received", {"contact": "p4", "origin": "x",
                                             "_dm_row": 42})
        n = h._message_queue.get_nowait()
        assert n.metadata["dm_notice_row"] == 42
        assert "_dm_row" not in n.metadata["dm_reply_notice"]

    def test_note_dm_notice_writes_the_store(self):
        h = self._handler()
        h.note_dm_notice(42, "held", "why")
        h._dm_store.notice.assert_called_once_with(42, "held", reason="why")

    def test_note_dm_notice_without_a_row_is_witnessed(self):
        h = self._handler()
        h.note_dm_notice(None, "held", "why")
        h._dm_store.notice.assert_not_called()
        assert h.stats["meshcore_dm_notice_unrecorded"] == 1

    def test_record_dm_refusal_writes_one_closed_row(self):
        h = self._handler()
        h.record_dm_refusal({"contact": "7eb0fa", "origin": "?872e"},
                            "not_sent", "unverified sender")
        h._dm_store.record.assert_called_once()
        args, kw = h._dm_store.record.call_args
        assert args[:3] == ("7eb0fa", "?872e", "not_sent")
        assert kw["reason"] == "unverified sender"


# ── the Delivery screen (closed enum, hfm #7) ──

class TestView:
    def test_every_notice_state_has_words(self):
        from utils import delivery_view as dv
        assert set(dv._DM_NOTICE_WORDS) == NOTICE_STATES

    def test_the_row_shows_its_notice(self, tmp_path):
        from tests.test_delivery_view_dm import _leg, _row, _view
        rows = [_row("delivered", notice="undeliverable",
                     notice_reason="requester identity unknown")]
        leg = _leg(_view(tmp_path, dm={"state": "ok", "rows": rows,
                                       "counts": {"delivered": 1}}))
        line = [ln for ln in leg.lines if "p3" in ln][0]
        assert "notice" in line and "requester identity unknown" in line


# ── code-review r1 (forked, contextless): 5 important, folded red-first ──

class TestR1ConsumedNeverVanishes:
    """#1: a request the DM leg consumed must leave a row when that leg
    cannot run — MeshCore down, or the →MC queue full."""

    def test_meshcore_down_leaves_a_not_sent_row(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h._note_bridge_slot_drop = MagicMock()
        h._resolve_bridge_target_channel = MagicMock(return_value=1)
        RNSMeshtasticBridge._bridge_to_meshcore_down(h, _rns("@7eb0fa hi"))
        (ctx, outcome, reason), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert (outcome, reason) == ("not_sent", "meshcore down")
        assert ctx["contact"] == "7eb0fa"

    def test_meshcore_down_unverified_reads_as_the_q7_refusal(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h._resolve_bridge_target_channel = MagicMock(return_value=1)
        RNSMeshtasticBridge._bridge_to_meshcore_down(
            h, _rns("@7eb0fa hi", verified=False))
        (_, outcome, reason), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert reason == "unverified sender"

    def test_meshcore_down_chatter_leaves_no_row(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h._resolve_bridge_target_channel = MagicMock(return_value=1)
        h._requeue_failed_message = MagicMock(return_value=True)
        RNSMeshtasticBridge._bridge_to_meshcore_down(h, _rns("hello all"))
        h._meshcore_handler.record_dm_refusal.assert_not_called()

    def test_a_full_meshcore_queue_leaves_a_row(self):
        from queue import Full
        h = _Host()
        h._bridge_to_meshcore_queue = MagicMock()
        h._bridge_to_meshcore_queue.put_nowait.side_effect = Full()
        h._fanout_count = MagicMock()
        h._fanout_warn = MagicMock()
        h._fan_out_to_meshcore(_rns("@7eb0fa hi"))
        (_, outcome, reason), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert (outcome, reason) == ("not_sent", "meshcore queue full")


class TestR2MeshOriginStaysInSpecScope:
    """r1 #2 widened Q1 to Mesh→RNS; Fable r2 D1 showed that takes every
    Meshtastic @-mention off the RNS side by SHAPE. Reverted to the spec's
    scope (RNS ingress) pending the operator's decision."""

    def _mesh(self, content):
        return SimpleNamespace(source_network="meshtastic",
                               source_address="!abc", content=content,
                               is_broadcast=True, metadata={},
                               via_internet=False)

    def test_a_mesh_at_mention_still_goes_to_rns(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h.health.get_subsystem_state = MagicMock(return_value="connected")
        h._process_mesh_to_rns = MagicMock()
        h._fan_out_to_meshcore = MagicMock()
        msg = self._mesh("@alice see you at 5")
        RNSMeshtasticBridge._dispatch_mesh_dequeued(h, msg)
        h._process_mesh_to_rns.assert_called_once_with(msg)
        h._fan_out_to_meshcore.assert_called_once_with(msg)

    def test_mesh_chatter_still_goes_to_rns(self):
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h.health.get_subsystem_state = MagicMock(return_value="connected")
        h._process_mesh_to_rns = MagicMock()
        h._fan_out_to_meshcore = MagicMock()
        msg = self._mesh("hello")
        RNSMeshtasticBridge._dispatch_mesh_dequeued(h, msg)
        h._process_mesh_to_rns.assert_called_once_with(msg)


class TestR1RouterHonesty:
    def test_rns_down_past_the_bound_says_so_not_identity(self, router):
        """#3: a degraded channel is not a claim about the requester."""
        router.r._connected_rns = False
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        router.clock["t"] += dnr.NOTICE_PATH_WAIT_S + 0.1
        router.r._drain_dm_notices()
        assert _notes(router.r) == [(7, "undeliverable", "rns not connected")]

    def test_a_lookup_error_retries_not_failed(self, router, monkeypatch):
        """#4: only the handoff can make a notice 'failed'."""
        calls = {"n": 0}

        def flaky(h):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("boundary")
            return True
        monkeypatch.setattr(router.rns.Transport, "has_path",
                            staticmethod(flaky))
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert _notes(router.r) == []
        assert router.r.stats["meshcore_dm_notice_lookup_error"] == 1
        router.r._drain_dm_notices()
        assert _notes(router.r) == [(7, "sent", "")]

    def test_a_lookup_error_to_the_bound_names_itself(self, router,
                                                       monkeypatch):
        def boom(h):
            raise TimeoutError("boundary")
        monkeypatch.setattr(router.rns.Transport, "has_path",
                            staticmethod(boom))
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        router.clock["t"] += dnr.NOTICE_PATH_WAIT_S + 0.1
        router.r._drain_dm_notices()
        assert _notes(router.r) == [(7, "undeliverable", "rns lookup error")]


class TestR1OneRowTwoNotices:
    """#5: no_receipt notice A then late notice B on ONE row — only the
    newest notice's receipt may set the row."""

    def _two(self, router):
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}
        router.r._route_dm_notice(_notice(req))
        router.r._route_dm_notice(_notice(req))
        return router.lxmf.sent

    def test_an_older_receipt_cannot_overwrite_the_newer(self, router):
        a, b = self._two(router)
        b.cbs["delivered"](None)
        a.cbs["failed"](None)
        assert _notes(router.r)[-1] == (7, "delivered", "")
        assert router.r.stats["meshcore_dm_notice_stale_receipt"] == 1

    def test_the_reverse_order_reads_the_newest_too(self, router):
        a, b = self._two(router)
        a.cbs["delivered"](None)
        b.cbs["failed"](None)
        assert _notes(router.r)[-1] == (7, "failed", "lxmf delivery failed")

    def test_a_superseded_pending_notice_is_not_sent_later(self, router):
        router.rns.path = False
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}
        router.r._route_dm_notice(_notice(req))
        router.r._route_dm_notice(_notice(req))
        router.rns.path = True
        router.r._drain_dm_notices()
        assert len(router.lxmf.sent) == 1
        assert router.r.stats["meshcore_dm_notice_superseded"] == 1


# ── Fable r2 (by running): 3 important + nits, folded red-first ──

class TestR2RelayedFailsClosed:
    """I1: MeshForge's Mesh→RNS relay sends a CLEAN body; the origin rides
    in the LXMF title + fields. Any relay signal holds the notice (Q4)."""

    def _req(self, content, source=MOC_GW, **meta):
        h = _Host()
        msg = _rns(content, source=source)
        msg.metadata.update(meta)
        h._process_bridge_to_meshcore(msg)
        _, kw = h._meshcore_handler.send_text.call_args
        return kw["reply_ctx"]["requester"]["relayed"]

    def test_clean_body_with_a_via_title(self):
        assert self._req("@7eb0fa hi",
                         lxmf_title="bob (!abc123) via Meshtastic") is True

    def test_meshforge_relay_field(self):
        assert self._req("@7eb0fa hi", lxmf_source_network="meshtastic") is True

    @pytest.mark.parametrize("body", ["[Mesh] @7eb0fa hi",
                                      "[RNS:627f] @7eb0fa hi"])
    def test_any_leading_wire_tag(self, body):
        assert self._req(body) is True

    def test_a_configured_bridge_identity(self):
        h = _Host()
        h.config.meshtastic_reemit = SimpleNamespace(
            enabled=True, source_identities=[MOC_GW.upper()])
        h._process_bridge_to_meshcore(_rns("@7eb0fa hi", source=MOC_GW))
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"]["relayed"] is True

    def test_a_default_destination_is_a_recipient_not_a_bridge(self):
        """Fable r3 I1: the operator's own NomadNet inbox is expected in
        default_lxmf_destinations (gateway preflight) — a request from it is
        DIRECT, and its notice is sent, not held."""
        h = _Host()
        h.config.rns = SimpleNamespace(get_lxmf_destinations=lambda: [COLUMBA])
        h._process_bridge_to_meshcore(_rns("@7eb0fa hi", source=COLUMBA))
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"]["relayed"] is False

    def test_a_direct_columba_request_is_not_relayed(self):
        assert self._req("@7eb0fa hi", source=COLUMBA,
                         lxmf_title="", lxmf_source_network=None) is False

    def test_ingress_carries_the_relay_signals(self):
        from gateway.bridge_rns_events_mixin import _lxmf_source_network
        assert _lxmf_source_network(SimpleNamespace(
            fields={"meshforge_source_network": "meshtastic"})) == "meshtastic"
        assert _lxmf_source_network(SimpleNamespace(
            fields={"meshforge_source_network": b"meshtastic"})) == "meshtastic"
        for odd in (None, "x", {"meshforge_source_network": 3}):
            assert _lxmf_source_network(SimpleNamespace(fields=odd)) is None
        assert _lxmf_source_network(object()) is None


class TestR2RowlessNoticesDoNotSupersede:
    def test_two_requesters_both_get_their_notice(self, router):
        """I2: store down → row None for both; neither supersedes."""
        router.rns.path = False
        other = "aa" * 16
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}, row=None))
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": other,
                                           "relayed": False}, row=None))
        router.rns.path = True
        router.r._drain_dm_notices()
        assert len(router.lxmf.sent) == 2
        assert "meshcore_dm_notice_superseded" not in router.r.stats


class TestR2SupervisorHandlerNotConsumed:
    def test_a_handler_without_reply_dms_leaves_the_chatter_leg(self):
        """I3: the supervisor handler takes no reply_ctx — consuming the
        request there would make it vanish."""
        h = _Host()
        h._meshcore_handler = SimpleNamespace(send_text=MagicMock())
        assert not h._consumed_by_dm_leg(_rns("@7eb0fa x"))


class TestR2Nits:
    def test_an_older_delivered_cannot_overwrite_a_newer_failed(self, router):
        """N4: M43 survived — the order that matters, pinned."""
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}
        router.r._route_dm_notice(_notice(req))
        router.r._route_dm_notice(_notice(req))
        a, b = router.lxmf.sent
        b.cbs["failed"](None)
        a.cbs["delivered"](None)
        assert _notes(router.r)[-1] == (7, "failed", "lxmf delivery failed")

    def test_a_handoff_failure_on_a_superseded_notice_is_not_written(
            self, router):
        """M25: the handoff-failure write is seq-guarded."""
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}

        def supersede_then_fail(lxm):
            router.r._claim_notice_seq(7)        # a newer notice arrives
            raise OSError("x")
        router.r._lxmf_router.handle_outbound.side_effect = supersede_then_fail
        router.r._route_dm_notice(_notice(req))
        assert (7, "failed", "OSError") not in _notes(router.r)

    def test_an_evicted_row_receipt_is_stale(self, router):
        """N5: past the seq cap, an old receipt cannot overwrite."""
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}
        router.r._route_dm_notice(_notice(req))
        (a,) = router.lxmf.sent
        for i in range(1000, 1000 + dnr.NOTICE_SEQ_CAP):
            router.r._claim_notice_seq(i)
        a.cbs["failed"](None)
        assert (7, "failed", "lxmf delivery failed") not in _notes(router.r)
        assert router.r.stats["meshcore_dm_notice_stale_receipt"] == 1

    def test_the_lookup_uses_the_requester_hash(self, router, monkeypatch):
        """M45: the fakes ignored the hash."""
        seen = []
        monkeypatch.setattr(router.rns.Transport, "has_path",
                            staticmethod(lambda h: seen.append(h) or True))
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert seen == [bytes.fromhex(COLUMBA)]

    def test_the_tx_guard_is_asked_before_the_handoff(self, router,
                                                      monkeypatch):
        """M16: the tx-guard call is pinned."""
        asked = []
        monkeypatch.setattr(dnr, "assert_rns_tx_allowed",
                            lambda **k: asked.append(k))
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert asked and asked[0]["kind"] == "lxmf_outbound"

    def test_no_lxmf_source_waits(self, router):
        """M21."""
        router.r._lxmf_source = None
        router.r._route_dm_notice(_notice({"leg": "rns", "lxmf": COLUMBA,
                                           "relayed": False}))
        assert router.lxmf.sent == []

    def test_internet_origin_is_not_consumed(self):
        """M24."""
        msg = _rns("@7eb0fa x")
        msg.via_internet = True
        assert not _Host()._consumed_by_dm_leg(msg)

    def test_bytes_content_is_not_consumed_and_does_not_raise(self):
        """N8."""
        assert not _Host()._consumed_by_dm_leg(_rns(b"@7eb0fa x"))

    def test_the_requester_survives_into_the_notice(self):
        """N3: M38 survived — the handler→router seam."""
        h = TestHandlerSide()._handler()
        req = {"leg": "rns", "lxmf": COLUMBA, "relayed": False}
        h._emit_dm_notice("✓ p4 received", {"contact": "p4", "origin": "x",
                                             "requester": req, "_dm_row": 1})
        n = h._message_queue.get_nowait()
        assert n.metadata["dm_reply_notice"]["requester"] == req

    def test_the_bridge_loop_drains_notices_and_dispatches(self):
        """N1/N2: M29 / M42 survived — the loop wiring, pinned."""
        import inspect
        from gateway.rns_bridge import RNSMeshtasticBridge
        src = inspect.getsource(RNSMeshtasticBridge._bridge_loop)
        assert "self._drain_dm_notices()" in src
        assert "self._dispatch_mesh_dequeued(msg)" in src
        assert "self._dispatch_rns_dequeued(msg)" in src
        assert "self._bridge_to_meshcore_down(msg)" in src


# ── Fable r3: 1 important (the r2 fold), nits — relay classification is ONE
#    pure function now (same defect kind twice → the seam + its table) ──

class TestR3RequesterRelayTable:
    @pytest.mark.parametrize("kw,want", [
        # direct
        (dict(), None),
        (dict(title=""), None),
        (dict(source_network="rns"), None),
        (dict(lxmf=COLUMBA, bridge_ids={MOC_GW}), None),
        (dict(content="@7eb0fa hi"), None),
        # Meshtastic known
        (dict(origin_label="!abc123"), "meshtastic"),
        (dict(source_network="meshtastic"), "meshtastic"),
        (dict(source_network="Meshtastic"), "meshtastic"),
        (dict(title="bob (!abc) via Meshtastic"), "meshtastic"),
        # relayed, origin mesh unknown
        (dict(content="[Mesh] @7eb0fa hi"), "relay"),
        (dict(content="  [RNS:627f] @7eb0fa hi"), "relay"),
        (dict(source_network="aredn"), "relay"),
        (dict(title="x via MeshCore"), "relay"),
        (dict(lxmf=MOC_GW, bridge_ids={MOC_GW}), "relay"),
        # junk shapes never raise, never read as a relay signal
        (dict(source_network=3, title=None, content=b"[x"), None),
    ])
    def test_table(self, kw, want):
        args = dict(origin_label="", content="@7eb0fa hi", title=None,
                    source_network=None, lxmf=None, bridge_ids=set())
        args.update(kw)
        assert dnr.requester_relay(**args) == want


class TestR3IngressWiring:
    """r3 N2: the title + MF relay field must reach the DM leg from the
    REAL _on_lxmf_receive (the helper alone was pinned)."""

    def test_on_lxmf_receive_carries_title_and_relay_field(
            self, tmp_path, monkeypatch):
        from tests.test_rns_ingress_policy import _fake_bridge, _lxmf
        monkeypatch.setattr("gateway.rns_bridge.HAS_RNS_SNIFFER", False)
        monkeypatch.setattr("commands.messaging.store_incoming",
                            lambda **kw: None)
        b = _fake_bridge(tmp_path, [], "observe")
        m = _lxmf(MOC_GW)
        m.title = b"bob (!abc) via Meshtastic"
        m.fields = {"meshforge_source_network": "meshtastic"}
        b._on_lxmf_receive(m)
        meta = b._rns_to_mesh_queue.get_nowait().metadata
        assert meta["lxmf_title"] == "bob (!abc) via Meshtastic"
        assert meta["lxmf_source_network"] == "meshtastic"


class TestR3Nits:
    def test_a_direct_repeat_leaves_a_row(self):
        """N3: a direct requester's repeat within the dedup window."""
        h = _Host()
        h._process_bridge_to_meshcore(_rns("@7eb0fa ok"))
        h._process_bridge_to_meshcore(_rns("@7eb0fa ok"))
        assert h._meshcore_handler.send_text.call_count == 1
        (_, outcome, reason), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert (outcome, reason) == ("not_sent", "duplicate within 60 s")

    def test_a_relayed_fan_in_copy_stays_rowless(self):
        h = _Host()
        for src in (MOC_GW, "bb" * 16):
            h._process_bridge_to_meshcore(
                _rns("[meshtastic ch2:!abc] @7eb0fa ok", source=src))
        h._meshcore_handler.record_dm_refusal.assert_not_called()

    def test_the_down_path_row_marks_the_claim(self):
        """N5: same origin shape as the live Q7 row."""
        from gateway.rns_bridge import RNSMeshtasticBridge
        h = _Host()
        h._resolve_bridge_target_channel = MagicMock(return_value=1)
        RNSMeshtasticBridge._bridge_to_meshcore_down(
            h, _rns("@7eb0fa hi", verified=False))
        (ctx, _, _), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert ctx["origin"] == "?872ea45d"

    def test_mqtt_origin_is_held_without_claiming_meshtastic(self):
        assert dnr.notice_route({"leg": "mqtt", "lxmf": None,
                                 "relayed": False}) == (
            "held", dnr.HELD_RELAY_REASON)

    def test_mqtt_origin_is_not_consumed(self):
        from gateway.bridge_health import MessageOrigin
        msg = _rns("@7eb0fa x")
        msg.origin = MessageOrigin.MQTT
        assert not _Host()._consumed_by_dm_leg(msg)


# ── Fable r4: relay detection missed a 4th shape (MF peer relay) — flipped
#    from "detect the relay" (denylist) to "only human-client fields are
#    direct" (allowlist) ──

class TestR4FieldAllowlist:
    def _relay(self, keys, **kw):
        args = dict(origin_label="", content="@7eb0fa hi", title="",
                    source_network=None, lxmf=COLUMBA, bridge_ids=set(),
                    field_keys=keys)
        args.update(kw)
        return dnr.requester_relay(**args)

    @pytest.mark.parametrize("keys", [(), (0x02,), (0x04, 0x0C),
                                      (0x30, 0x31, 0x40)])
    def test_human_client_fields_are_direct(self, keys):
        assert self._relay(keys) is None

    @pytest.mark.parametrize("keys", [
        ("meshforge_relayed_by",), ("meshforge_origin_source_id", 0x02),
        (0x01,), (0x0B,), (0x0D,), (0x0E,), (0xFB,), (0xFF,), (True,),
        (b"x",), None, "x"])
    def test_anything_else_is_a_relay(self, keys):
        assert self._relay(keys) == "relay"

    @pytest.mark.parametrize("title", [
        "MeshForge Gateway (relay)", "Meshtastic", "MeshCore",
        "MeshAnchor Gateway", "MeshForge", " meshforge gateway "])
    def test_bridge_titles_are_relays(self, title):
        assert self._relay((), title=title) == "relay"

    def test_a_missing_field_key_list_fails_closed(self):
        h = _Host()
        msg = _rns("@7eb0fa hi")
        del msg.metadata["lxmf_field_keys"]
        h._process_bridge_to_meshcore(msg)
        _, kw = h._meshcore_handler.send_text.call_args
        assert kw["reply_ctx"]["requester"]["relayed"] is True


class TestR4MfPeerRelayEndToEnd:
    """I1: MF `_maybe_relay_to_peers` — clean body, title 'MeshForge
    Gateway (relay)' or the original, meshforge_relayed_by fields, NO
    meshforge_source_network — through the REAL ingress → held."""

    @pytest.mark.parametrize("title", [b"MeshForge Gateway (relay)", b"",
                                       b"hi"])
    def test_held_not_sent_to_the_gateway(self, tmp_path, monkeypatch,
                                          title):
        from tests.test_rns_ingress_policy import _fake_bridge, _lxmf
        monkeypatch.setattr("gateway.rns_bridge.HAS_RNS_SNIFFER", False)
        monkeypatch.setattr("commands.messaging.store_incoming",
                            lambda **kw: None)
        b = _fake_bridge(tmp_path, [], "observe")
        m = _lxmf(MOC_GW)
        m.content = b"@7eb0fa hi"
        m.title = title
        m.fields = {"meshforge_relayed_by": "aa" * 16,
                    "meshforge_origin_source_id": COLUMBA,
                    "meshforge_origin_title": "",
                    "meshforge_content_id": "x"}
        b._on_lxmf_receive(m)
        msg = b._rns_to_mesh_queue.get_nowait()
        h = _Host()
        h._process_bridge_to_meshcore(msg)
        _, kw = h._meshcore_handler.send_text.call_args
        req = kw["reply_ctx"]["requester"]
        assert req["relayed"] is True
        assert dnr.notice_route(req) == ("held", dnr.HELD_RELAY_REASON)

    def test_ingress_never_carries_field_values(self, tmp_path, monkeypatch):
        from tests.test_rns_ingress_policy import _fake_bridge, _lxmf
        monkeypatch.setattr("gateway.rns_bridge.HAS_RNS_SNIFFER", False)
        monkeypatch.setattr("commands.messaging.store_incoming",
                            lambda **kw: None)
        b = _fake_bridge(tmp_path, [], "observe")
        m = _lxmf(COLUMBA)
        m.fields = {0x02: b"secret-telemetry"}
        b._on_lxmf_receive(m)
        meta = b._rns_to_mesh_queue.get_nowait().metadata
        assert meta["lxmf_field_keys"] == (0x02,)
        assert "secret" not in repr(meta)


class TestR4Nits:
    def test_a_local_meshtastic_copy_does_not_double_row(self):
        """N2: relayed copy first (row + DM), then the box's own
        Meshtastic copy — no 'duplicate' row for a request that went."""
        h = _Host()
        h._process_bridge_to_meshcore(
            _rns("[meshtastic ch2:!abc] @7eb0fa ok", source=MOC_GW))
        local = SimpleNamespace(source_network="meshtastic",
                                source_address="!abc",
                                content="[meshtastic ch2:!abc] @7eb0fa ok",
                                is_broadcast=True, metadata={},
                                via_internet=False)
        h._process_bridge_to_meshcore(local)
        h._meshcore_handler.record_dm_refusal.assert_not_called()

    @pytest.mark.parametrize("req", [
        {"leg": "rns", "lxmf": COLUMBA},
        {"leg": "rns", "lxmf": COLUMBA, "relayed": 1},
        {"leg": "rns", "lxmf": COLUMBA, "relayed": False, "via": "relay"}])
    def test_a_malformed_requester_is_held(self, req):
        """N3."""
        assert dnr.notice_route(req)[0] == "held"

    def test_an_unverified_tag_is_not_the_rows_origin(self):
        """N4: '[Mesh:bob]' from an unverified sender is a claim."""
        h = _Host()
        h._process_bridge_to_meshcore(
            _rns("[Mesh:bob] @7eb0fa hi", verified=False))
        (ctx, _, _), _ = h._meshcore_handler.record_dm_refusal.call_args
        assert ctx["origin"] == "?872ea45d"
