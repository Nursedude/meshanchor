"""BIC-2 MA slice 1b — every bridged reply DM leaves ONE row (seam 2).

Driven through the real MeshCoreHandler send path with a fake companion
(the 1a harness). The store is the public reader; no SQL here.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.dm_delivery import DmDeliveryStore
from gateway.meshcore_dm_reply import ack_code_hex

import tests.test_meshcore_dm_reply as _r1a   # module import: not re-collected here

CTX = {"contact": "p3", "origin": "moc3"}


def _ok(code_byte, timeout_ms=2000):
    async def send_msg(contact, text):
        return SimpleNamespace(is_error=lambda: False, payload={
            "expected_ack": bytes([0, 0, 0, code_byte]),
            "suggested_timeout": timeout_ms})
    return send_msg


class _Base(_r1a.TestUnwatchedSendsAdvanceTheRadioTable):
    """Inherits the real-handler fixture; adds a scratch store."""

    @pytest.fixture
    def store(self, handler, tmp_path):
        s = DmDeliveryStore(db_path=tmp_path / "delivery_counters.db")
        handler._dm_store = s
        return s

    def _wire(self, handler, send_msg, contacts=None):
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(
            payload=contacts if contacts is not None
            else [{"public_key": b"\xab\xcd", "adv_name": "p3"}]))
        cmds.send_msg = send_msg
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)

    def _reply(self, handler, dest="p3"):
        return asyncio.run(handler._send_message(
            "hi", destination=dest, reply_ctx=dict(CTX)))

    @staticmethod
    def _one(store):
        rows = store.recent()
        assert len(rows) == 1, rows
        return rows[0]

    def test_eight_unwatched_dms_make_a_watch_unconfirmable(self, handler):
        pass   # inherited fixture only


class TestEveryReplyBranchWritesARow(_Base):
    def test_watched_reply_then_ack_reads_delivered(self, handler, store):
        self._wire(handler, _ok(1))
        assert self._reply(handler) is True
        row = self._one(store)
        assert (row["status"], row["contact"], row["origin"]) == (
            "waiting", "p3", "moc3")
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 1]))})))
        assert self._one(store)["status"] == "delivered"

    def test_watch_that_closes_unanswered_reads_no_receipt(
            self, handler, store, monkeypatch):
        import gateway.meshcore_dm_reply as mod
        now = [1000.0]
        monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
        self._wire(handler, _ok(2, timeout_ms=2000))
        self._reply(handler)
        now[0] += 1000.0
        handler._sweep_dm_acks()
        assert self._one(store)["status"] == "no_receipt"

    def test_refused_reply_reads_refused_with_the_reason(self, handler, store):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 3, "code_string": "ERR_CODE_TABLE_FULL"})))
        self._reply(handler)
        row = self._one(store)
        assert row["status"] == "refused"
        assert row["reason"] == "ERR_CODE_TABLE_FULL"

    @pytest.mark.parametrize("why", ["timeout", "no_event_received"])
    def test_companion_no_answer_reads_send_error(self, handler, store, why):
        # r3 I1: the wait expired after the command was written
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload={"reason": why})))
        self._reply(handler)
        row = self._one(store)
        assert row["status"] == "send_error" and row["reason"] == why

    def test_unresolved_contact_reads_no_contact(self, handler, store):
        self._wire(handler, _ok(3), contacts=[])
        assert self._reply(handler, dest="nobody") is False
        assert self._one(store)["status"] == "no_contact"

    def test_send_without_an_ack_code_reads_unwatchable(self, handler, store):
        async def send_msg(contact, text):
            return SimpleNamespace(is_error=lambda: False, payload={})
        self._wire(handler, send_msg)
        self._reply(handler)
        assert self._one(store)["status"] == "unwatchable"

    def test_overwritten_watch_reads_cannot_confirm(self, handler, store):
        n = [0]

        async def send_msg(contact, text):
            n[0] += 1
            return SimpleNamespace(is_error=lambda: False, payload={
                "expected_ack": bytes([0, 0, 0, n[0]]),
                "suggested_timeout": 60000})
        self._wire(handler, send_msg)
        self._reply(handler)
        for _ in range(8):     # plain DMs push it out of the 8-slot table
            asyncio.run(handler._send_message("plain", destination="p3"))
        row = self._one(store)
        assert row["status"] == "cannot_confirm"
        assert row["reason"] == "table"

    def test_plain_dm_without_reply_ctx_writes_no_row(self, handler, store):
        # slice 2 scope (TUI/API DMs) — 1b stores bridged replies only
        self._wire(handler, _ok(4))
        asyncio.run(handler._send_message("plain", destination="p3"))
        assert store.recent() == []


class _Broken:
    def __getattr__(self, name):
        def boom(*a, **k):
            raise OSError("disk full")
        return boom


class TestAStoreFailureNeverBreaksTheDm(_Base):
    def test_broken_store_still_sends_notifies_and_is_witnessed(
            self, handler):
        handler._dm_store = _Broken()
        self._wire(handler, _ok(5))
        assert self._reply(handler) is True
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 5]))})))
        notice = handler._message_queue.get_nowait().content
        assert notice.startswith("✓")
        assert handler.stats.get("meshcore_dm_store_error", 0) >= 1

    def test_no_store_at_all_is_witnessed_not_silent(self, handler):
        handler._dm_store = None
        self._wire(handler, _ok(6))
        assert self._reply(handler) is True
        assert handler.stats.get("meshcore_dm_store_unavailable", 0) >= 1


class TestClosedEnumsHaveClosedConsumers:
    def test_every_watch_outcome_kind_maps_to_a_store_word(self):
        # hfm #7: a new PendingDmAcks kind must fail HERE, not KeyError live
        from gateway.dm_delivery import OUTCOMES
        from gateway.meshcore_dm_ack_mixin import (
            MeshCoreDmAckMixin, _DM_STORE_OUTCOME)
        assert set(_DM_STORE_OUTCOME) == set(MeshCoreDmAckMixin._DM_OUTCOME_STAT)
        assert set(_DM_STORE_OUTCOME.values()) <= OUTCOMES


class TestTheStoreNeverCostsTheNotice:
    def test_a_store_side_fault_still_emits_the_notice(self, tmp_path,
                                                       monkeypatch):
        # a kind the stat map knows but the store map lost: the store step
        # runs BEFORE the notice and must not cost it
        import gateway.meshcore_dm_ack_mixin as mx
        from gateway.meshcore_dm_reply import DmAckOutcome
        from tests.test_meshcore_dm_reply import _bare_handler
        monkeypatch.delitem(mx._DM_STORE_OUTCOME, "delivered")
        h = _bare_handler()
        h._dm_store = DmDeliveryStore(db_path=tmp_path / "d.db")
        rid = h._dm_store.open("p3", "moc3", window_s=6.0)
        o = DmAckOutcome("delivered", "00000001",
                         {"contact": "p3", "origin": "moc3", "_dm_row": rid},
                         6.0, 0.5)
        h._report_dm_outcomes([o])
        assert h._message_queue.get_nowait().content.startswith("✓")
        assert h.stats.get("meshcore_dm_store_error") == 1


class TestReviewR1RepliesLostBeforeTheSendStillLeaveARow(_Base):
    """r1 I1: a reply dropped before or during the send is a row too."""

    def test_not_connected_reads_not_sent(self, handler, store):
        handler._connected = False
        assert self._reply(handler) is False
        row = self._one(store)
        assert row["status"] == "not_sent" and "not connected" in row["reason"]

    def test_send_call_exception_reads_send_error_type_only(self, handler, store):
        # r2 I4: send_msg itself raised — it may have aired; r2 N1: the
        # reason is the exception TYPE, never its message (may quote text)
        self._wire(handler, AsyncMock(side_effect=TimeoutError("SECRET-BODY")))
        assert self._reply(handler) is False
        row = self._one(store)
        assert row["status"] == "send_error"
        assert row["reason"] == "TimeoutError"

    def test_contact_lookup_exception_reads_not_sent(self, handler, store):
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(side_effect=OSError("serial gone"))
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)
        assert self._reply(handler) is False
        row = self._one(store)
        assert row["status"] == "not_sent" and row["reason"] == "OSError"

    def test_tx_guard_refusal_reads_not_sent_and_still_raises(
            self, handler, store, monkeypatch):
        from utils import tx_guard

        def refuse(**kw):
            raise tx_guard.TransmitBlocked("refused for the test")
        monkeypatch.setattr(tx_guard, "assert_meshcore_tx_allowed", refuse)
        self._wire(handler, _ok(7))
        with pytest.raises(tx_guard.TransmitBlocked):
            self._reply(handler)
        row = self._one(store)
        assert row["status"] == "not_sent" and "tx_guard" in row["reason"]



# ── review r2 (Fable by running) folds ──

class TestR2OneRowFromAcceptance(_Base):
    """I3: the row opens at send_text (acceptance); every path closes it."""

    def _text(self, handler, dest="p3", ctx=None):
        return handler.send_text("hi", dest, 0,
                                 reply_ctx=dict(ctx or CTX))

    def test_send_text_while_disconnected_reads_not_sent(self, handler, store):
        handler._connected = False
        assert self._text(handler) is False
        row = self._one(store)
        assert row["status"] == "not_sent" and row["reason"] == "not connected"

    def test_send_text_with_a_full_queue_reads_not_sent(self, handler, store):
        from queue import Full
        handler._connected = True
        handler._send_queue = MagicMock(put_nowait=MagicMock(side_effect=Full))
        assert self._text(handler) is False
        row = self._one(store)
        assert row["status"] == "not_sent" and "queue full" in row["reason"]

    def test_accepted_reply_rides_its_row_to_the_worker_one_row(
            self, handler, store):
        handler._connected = True
        assert self._text(handler) is True
        assert self._one(store)["status"] == "queued"
        msg = handler._send_queue.get_nowait()
        self._wire(handler, _ok(9))
        asyncio.run(handler._send_message(
            msg.content, destination="p3",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        row = self._one(store)           # the SAME row, now aired
        assert row["status"] == "waiting" and row["ts_aired"] is not None

    def test_a_cancelled_send_leaves_an_open_row_never_zero(
            self, handler, store):
        handler._connected = True
        self._text(handler)
        msg = handler._send_queue.get_nowait()

        async def hang(contact, text):
            raise asyncio.CancelledError()
        self._wire(handler, hang)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(handler._send_message(
                msg.content, destination="p3",
                reply_ctx=msg.metadata["dm_reply_ctx"]))
        assert self._one(store)["status"] == "queued"   # → unknown later

    def test_notice_metadata_never_carries_the_row_id(self, handler, store):
        self._wire(handler, _ok(10), contacts=[])
        handler._connected = True
        handler.send_text("hi", "nobody", 0, reply_ctx=dict(CTX))
        msg = handler._send_queue.get_nowait()
        asyncio.run(handler._send_message(
            msg.content, destination="nobody",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        notice = handler._message_queue.get_nowait()
        assert "_dm_row" not in notice.metadata["dm_reply_notice"]
        assert notice.metadata["dm_refusal"] is True     # three an hour
        assert self._one(store)["status"] == "no_contact"


class TestR2WeakPins(_Base):
    def test_registration_failure_leaves_exactly_one_unwatchable_row(
            self, handler, store):
        # m13/m14/m15: open-left, zero rows, double row — all must fail here
        handler._dm_acks.register = MagicMock(side_effect=RuntimeError("x"))
        self._wire(handler, _ok(11))
        handler._connected = True
        handler.send_text("hi", "p3", 0, reply_ctx=dict(CTX))
        msg = handler._send_queue.get_nowait()
        asyncio.run(handler._send_message(
            msg.content, destination="p3",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        row = self._one(store)
        assert row["status"] == "unwatchable"
        assert "registration" in row["reason"]

    def test_stored_window_is_the_watch_window(self, handler, store):
        # r2 N3 / m30: a tiny suggested_timeout is floored by the watch
        from gateway.meshcore_dm_reply import MIN_DM_ACK_WINDOW_S
        self._wire(handler, _ok(12, timeout_ms=1))
        self._reply(handler)
        assert self._one(store)["window_s"] == MIN_DM_ACK_WINDOW_S

    def test_delivered_row_carries_its_elapsed(self, handler, store):
        # m23
        self._wire(handler, _ok(13))
        self._reply(handler)
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 13]))})))
        row = self._one(store)
        assert row["status"] == "delivered" and row["elapsed_s"] is not None

    def test_a_failed_plain_dm_writes_no_row(self, handler, store):
        # m29: no reply_ctx = not a bridged reply = no row
        handler._connected = False
        asyncio.run(handler._send_message("plain", destination="p3"))
        assert handler.send_text("plain", "p3", 0) is False
        assert store.recent() == []


def test_handler_constructs_when_the_store_cannot_open(monkeypatch):
    # m19: a failing store never stops the gateway; the handler runs on
    # with no store (every reply then bumps meshcore_dm_store_unavailable)
    import threading
    from queue import Queue
    import gateway.dm_delivery as dd
    from gateway.meshcore_handler import MeshCoreHandler

    def boom(*a, **k):
        raise OSError("read-only file system")
    monkeypatch.setattr(dd, "DmDeliveryStore", boom)
    cfg = SimpleNamespace(
        meshcore=SimpleNamespace(
            enabled=True, device_path='/dev/null', baud_rate=115200,
            connection_type='serial', tcp_host='localhost', tcp_port=4000,
            auto_fetch_messages=True, bridge_channels=True,
            bridge_dms=True, simulation_mode=True,
            channel_poll_interval_sec=5),
        meshtastic=SimpleNamespace(host='localhost', port=4403))
    h = MeshCoreHandler(
        config=cfg, node_tracker=MagicMock(), health=MagicMock(),
        stop_event=threading.Event(), stats={'errors': 0},
        stats_lock=threading.Lock(), message_queue=Queue(maxsize=10))
    assert h._dm_store is None


# ── review r3 surviving-mutant pins ──

class TestR3Pins(_Base):
    def test_a_bool_row_id_is_not_a_row(self):
        # m03: True == 1 in Python — a bool must never address row 1
        from gateway.meshcore_dm_ack_mixin import _dm_row_of
        assert _dm_row_of({"_dm_row": True}) is None
        assert _dm_row_of({"_dm_row": 7}) == 7

    def test_a_forwarded_ctx_is_never_accepted_twice(self, handler, store):
        # m04
        ctx = handler._accept_dm_reply(dict(CTX))
        assert handler._accept_dm_reply(ctx) is ctx
        assert len(store.recent()) == 1

    def test_late_ack_through_the_handler_reads_late(
            self, handler, store, monkeypatch):
        # m30: the store-level overwrite, driven end to end
        import gateway.meshcore_dm_reply as mod
        now = [1000.0]
        monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
        self._wire(handler, _ok(20, timeout_ms=2000))
        self._reply(handler)
        now[0] += 1000.0
        handler._sweep_dm_acks()
        assert self._one(store)["status"] == "no_receipt"
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 20]))})))
        assert self._one(store)["status"] == "late"

    def test_a_fault_after_registration_leaves_the_watch_owning_the_row(
            self, handler, store, monkeypatch):
        # m31: once register() took it, the except branch must not close it
        self._wire(handler, _ok(21))
        real = handler._report_dm_outcomes
        calls = [0]

        def boom_once(outs):        # only the call right after register()
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("after register")
            return real(outs)
        monkeypatch.setattr(handler, "_report_dm_outcomes", boom_once)
        handler._connected = True
        handler.send_text("hi", "p3", 0, reply_ctx=dict(CTX))
        msg = handler._send_queue.get_nowait()
        asyncio.run(handler._send_message(
            msg.content, destination="p3",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        assert self._one(store)["status"] == "waiting"


class TestR3AcceptedButNeverQueued(_Base):
    def test_send_text_fault_after_acceptance_closes_not_sent(
            self, handler, store):
        # r3 nit / mutant R2: channel=None → int(None) raises after accept
        handler._connected = True
        with pytest.raises(TypeError):
            handler.send_text("hi", "p3", None, reply_ctx=dict(CTX))
        row = self._one(store)
        assert row["status"] == "not_sent" and row["reason"] == "TypeError"


# ── review r4 folds ──

class TestR4RefusedOnlyOnPositiveEvidence(_Base):
    """Same kind twice (r3 I1, r4 nit 2) → the seam: "refused" only when the
    companion sent a device ERR frame; any other ERROR event is UNKNOWN."""

    @pytest.mark.parametrize("payload", [
        {"reason": "Timeout"}, {"reason": "timeout "}, {"reason": "error"},
        {}, {"reason": "no_event_received"}])
    def test_any_error_without_a_device_frame_is_send_error(
            self, handler, store, payload):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload=payload)))
        self._reply(handler)
        assert self._one(store)["status"] == "send_error"
        n = handler._message_queue.get_nowait().content
        assert n.startswith("?") and "not delivered" not in n

    @pytest.mark.parametrize("payload", [
        {"error_code": 3}, {"code_string": "ERR_CODE_TABLE_FULL"}])
    def test_a_device_err_frame_is_refused(self, handler, store, payload):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload=payload)))
        self._reply(handler)
        assert self._one(store)["status"] == "refused"
        n = handler._message_queue.get_nowait().content
        assert n.startswith("✗") and "not delivered" in n


class TestR4QueuedMeansNotNotSent(_Base):
    def test_a_fault_after_the_put_leaves_the_row_open(self, handler, store,
                                                       monkeypatch):
        # r4 I1: queued → it will air; never "provably not sent"
        handler._connected = True

        def boom(**kw):
            raise RuntimeError("chat log broke")
        monkeypatch.setattr(handler, "record_chat_message", boom)
        with pytest.raises(RuntimeError):
            handler.send_text("hi", "p3", 0, reply_ctx=dict(CTX))
        assert handler._send_queue.qsize() == 1
        assert self._one(store)["status"] == "queued"


class TestR4GuardFault(_Base):
    def test_a_guard_fault_is_not_sent_type_only_and_still_raises(
            self, handler, store, monkeypatch):
        # m06–m09: the guard-fault fold had no test
        from utils import tx_guard

        def broken(**kw):
            raise RuntimeError("SECRET-DETAIL")
        monkeypatch.setattr(tx_guard, "assert_meshcore_tx_allowed", broken)
        self._wire(handler, _ok(30))
        with pytest.raises(RuntimeError):
            self._reply(handler)
        row = self._one(store)
        assert row["status"] == "not_sent"
        assert row["reason"] == "tx_guard error RuntimeError"


def test_refusal_notice_never_raises_on_an_odd_err():
    # r4 nit 3: documented "never raises"
    from tests.test_meshcore_dm_reply import _bare_handler

    class Odd:
        def __str__(self):
            raise RuntimeError("no str")
    h = _bare_handler()
    h._notice_dm_refused("p3", Odd(), {"contact": "p3"})
    assert h.stats.get("meshcore_dm_notice_error", 0) + \
        h.stats.get("meshcore_dm_store_unavailable", 0) >= 1


# ── review r5 folds ──

class TestR5NoLibraryTextInTheReason(_Base):
    """Same kind twice (r2 N1, r5 I1) → the seam: a companion reason is a
    bare token from reason/code_string or a fixed word; the store refuses
    any reason that is not a plain short word."""

    @pytest.mark.parametrize("payload, want", [
        ({"error": "write failed: could not send b'[RNS:moc3] SECRET-BODY'"},
         "companion error"),
        ({"reason": "meet at the SECRET place"}, "companion error"),
        # a one-word exception message is still message text, never a token
        ({"error": "SECRETWORD"}, "companion error"),
        ({"reason": "timeout"}, "timeout"),
        ({"reason": "no_event_received"}, "no_event_received"),
    ])
    def test_send_error_reason_is_a_token_or_a_fixed_word(
            self, handler, store, payload, want):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload=payload)))
        self._reply(handler)
        row = self._one(store)
        assert row["status"] == "send_error" and row["reason"] == want

    def test_a_device_refusal_keeps_its_code_string(self, handler, store):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 3, "code_string": "ERR_CODE_TABLE_FULL"})))
        self._reply(handler)
        assert self._one(store)["reason"] == "ERR_CODE_TABLE_FULL"

    @pytest.mark.parametrize("payload", [
        {"reason": "timeout", "error_code": None}, {"code_string": ""},
        {"error_code": True}])
    def test_empty_device_fields_are_not_evidence(self, handler, store, payload):
        # r5 nit 5: presence of a key is not a device ERR frame
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload=payload)))
        self._reply(handler)
        assert self._one(store)["status"] == "send_error"


class TestR5FailedContactLookup(_Base):
    @pytest.mark.parametrize("payload", [
        {"reason": "timeout"}, {"error_code": 5, "code_string": "ERR_X"}])
    def test_a_failed_lookup_is_not_sent_not_no_contact(self, handler, store,
                                                        payload):
        # r5 #2: an unobservable list is not "no contact matched"
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload=payload))
        cmds.send_msg = AsyncMock()
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)
        assert self._reply(handler) is False
        row = self._one(store)
        assert row["status"] == "not_sent"
        assert row["reason"] == "contact lookup failed"
        cmds.send_msg.assert_not_called()


class TestR5OutcomeWithoutARow(_Base):
    def test_store_down_at_accept_and_air_still_records_the_outcome(
            self, handler, store, monkeypatch):
        # r5 #4: never zero rows once the store answers again
        real_accept, real_open = store.accept, store.open

        def down(*a, **k):
            raise OSError("locked")
        monkeypatch.setattr(store, "accept", down)
        monkeypatch.setattr(store, "open", down)
        self._wire(handler, _ok(40))
        handler._connected = True
        handler.send_text("hi", "p3", 0, reply_ctx=dict(CTX))
        msg = handler._send_queue.get_nowait()
        asyncio.run(handler._send_message(
            msg.content, destination="p3",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        monkeypatch.setattr(store, "accept", real_accept)
        monkeypatch.setattr(store, "open", real_open)
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 40]))})))
        assert self._one(store)["status"] == "delivered"


class TestR5Pins(_Base):
    def test_accept_never_mutates_the_callers_ctx(self, handler, store):
        # m59
        ctx = dict(CTX)
        handler._accept_dm_reply(ctx)
        assert ctx == CTX


# ── review r6 folds ──

class TestR6FallbackRowIsTheOneRow(_Base):
    def test_store_down_then_no_receipt_then_late_is_one_row(
            self, handler, store, monkeypatch):
        # r6 I1: the recorded fallback row must be the row the late ACK
        # overwrites — never a second row
        import gateway.meshcore_dm_reply as mod
        now = [1000.0]
        monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
        real_accept, real_open = store.accept, store.open

        def down(*a, **k):
            raise OSError("locked")
        monkeypatch.setattr(store, "accept", down)
        monkeypatch.setattr(store, "open", down)
        self._wire(handler, _ok(50, timeout_ms=2000))
        handler._connected = True
        handler.send_text("hi", "p3", 0, reply_ctx=dict(CTX))
        msg = handler._send_queue.get_nowait()
        asyncio.run(handler._send_message(
            msg.content, destination="p3",
            reply_ctx=msg.metadata["dm_reply_ctx"]))
        monkeypatch.setattr(store, "accept", real_accept)
        monkeypatch.setattr(store, "open", real_open)
        now[0] += 1000.0
        handler._sweep_dm_acks()
        first = self._one(store)
        assert first["status"] == "no_receipt"
        assert first["elapsed_s"] is not None        # r6 N2: the fallback's own
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 50]))})))
        row = self._one(store)
        assert row["status"] == "late"
        assert row["elapsed_s"] is not None          # r6 N2


class TestR6Pins(_Base):
    def test_failed_lookup_tells_the_requester_and_records_the_drop(
            self, handler, store):
        # m15 + m16
        from gateway import delivery_counters as dc
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload={"reason": "timeout"}))
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)
        self._reply(handler)
        n = handler._message_queue.get_nowait().content
        assert n.startswith("✗") and "lookup failed" in n
        evs = [e for e in dc.get_singleton().recent()
               if e.protocol == "meshcore"]
        assert evs and evs[-1].state is dc.DeliveryState.DROPPED

    def test_device_refusal_with_free_text_stores_and_says_the_token(
            self, handler, store):
        # m20 + r6 P1: the notice too, never the free-text "error"
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 2, "error": "boom b'SECRET-BODY'"})))
        self._reply(handler)
        assert self._one(store)["reason"] == "companion error"
        n = handler._message_queue.get_nowait().content
        assert "SECRET" not in n and n.startswith("✗")

    def test_whitespace_code_string_is_not_evidence(self, handler, store):
        # m11
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload={"code_string": "   "})))
        self._reply(handler)
        assert self._one(store)["status"] == "send_error"

    def test_code_string_wins_over_reason(self, handler, store):
        # m05
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 3, "code_string": "ERR_A", "reason": "r_b"})))
        self._reply(handler)
        assert self._one(store)["reason"] == "ERR_A"


@pytest.mark.parametrize("bad", ["abc\n", "ERR_X\n"])
def test_a_trailing_newline_is_not_a_word(bad):
    # r6 N1: `$` matches before a final newline
    from gateway.dm_delivery import UNRECORDABLE, reason_word
    from gateway.meshcore_dm_reply import companion_reason_word
    assert reason_word(bad) == UNRECORDABLE
    assert companion_reason_word(SimpleNamespace(
        payload={"code_string": bad})) == "companion error"


# ── BIC-2 MA 1c (operator grilling 12-12): resolution through the real
# send path. Plan: .claude/plans/bic2_ma_1c_contact_resolution_2026_12_12.md

P4 = {"public_key": bytes.fromhex("7eb0fa28" + "11" * 28),
      "adv_name": "meshanchor p4"}
BASE = {"public_key": bytes.fromhex("aabbccdd" + "22" * 28),
        "adv_name": "Base Uno"}
BASE2 = {"public_key": bytes.fromhex("aabb0000" + "33" * 28),
         "adv_name": "Basecamp"}


def _drain(handler):
    out = []
    while not handler._message_queue.empty():
        out.append(handler._message_queue.get_nowait().content)
    return out


class TestR1cResolution(_Base):
    def _reply(self, handler, dest="p3"):
        # live traffic: the ctx's contact IS the @query the sender typed
        return asyncio.run(handler._send_message(
            "hi", destination=dest,
            reply_ctx={"contact": dest, "origin": "moc3"}))

    def test_ambiguous_query_sends_nothing_and_reads_ambiguous(
            self, handler, store):
        sent = AsyncMock()
        self._wire(handler, sent, contacts=[BASE, BASE2, P4])
        assert self._reply(handler, dest="base") is False
        sent.assert_not_called()                      # Q14b: no TX
        row = self._one(store)
        assert row["status"] == "ambiguous" and row["contact"] == "base"
        (text,) = _drain(handler)
        assert "matches 2 MeshCore contacts" in text
        assert '"Base Uno" (aabbccdd)' in text and '"Basecamp" (aabb0000)' in text

    def test_row_records_the_query_and_the_resolved_contact(
            self, handler, store):
        self._wire(handler, _ok(7), contacts=[P4, BASE])
        assert self._reply(handler, dest="MeshAnchor") is True
        row = self._one(store)
        assert row["contact"] == "MeshAnchor"
        assert (row["resolved_name"], row["resolved_pk"]) == (
            "meshanchor p4", "7eb0fa28")

    def test_delivered_notice_names_the_resolved_contact(self, handler, store):
        self._wire(handler, _ok(8), contacts=[P4, BASE])
        self._reply(handler, dest="meshanchor")
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 8]))})))
        texts = _drain(handler)
        assert any(t.startswith('✓ "meshanchor p4" (7eb0fa28) received')
                   for t in texts), texts

    def test_no_receipt_notice_names_the_resolved_contact(
            self, handler, store, monkeypatch):
        import gateway.meshcore_dm_reply as mod
        now = [1000.0]
        monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
        self._wire(handler, _ok(9), contacts=[P4])
        self._reply(handler, dest="7eb0fa")
        now[0] += 1000.0
        handler._sweep_dm_acks()
        texts = _drain(handler)
        assert any(t.startswith('✗ "meshanchor p4" (7eb0fa28): no receipt')
                   for t in texts), texts

    def test_mid_key_fragment_reads_no_contact(self, handler, store):
        sent = AsyncMock()
        self._wire(handler, sent, contacts=[P4])
        assert self._reply(handler, dest="b0fa28") is False      # Q14c
        sent.assert_not_called()
        assert self._one(store)["status"] == "no_contact"

    def test_ambiguous_plain_dm_writes_no_row_sends_nothing_is_witnessed(
            self, handler, store):
        sent = AsyncMock()
        self._wire(handler, sent, contacts=[BASE, BASE2])
        assert asyncio.run(handler._send_message("hi", destination="base")) is False
        sent.assert_not_called()
        assert store.recent() == []
        assert handler.stats.get("meshcore_dm_dropped_contact_ambiguous") == 1


class TestR7NitCtxNamesNeverRaise:
    def test_a_raising_str_reads_unknown(self):
        from gateway.meshcore_dm_ack_mixin import _ctx_names

        class Bad:
            def __str__(self):
                raise RuntimeError("no")
        assert _ctx_names({"contact": Bad(), "origin": "o"}) == ("?", "o")


class TestR7TestGaps(_Base):
    """1b r7 test gaps carried into 1c: m03, m09, m46."""

    def test_m03_store_down_at_accept_then_registration_fails_one_row(
            self, handler, store, monkeypatch):
        real_accept = store.accept
        store.accept = lambda *a, **k: (_ for _ in ()).throw(OSError("busy"))
        self._wire(handler, _ok(11), contacts=[P4])
        monkeypatch.setattr(handler._dm_acks, "register",
                            lambda *a, **k: (_ for _ in ()).throw(
                                RuntimeError("register broke")))
        asyncio.run(handler._send_message(
            "hi", destination="meshanchor",
            reply_ctx={"contact": "meshanchor", "origin": "moc3"}))
        store.accept = real_accept
        row = self._one(store)                     # the open() fallback row
        assert row["status"] == "unwatchable"
        assert (row["resolved_name"], row["resolved_pk"]) == (
            "meshanchor p4", "7eb0fa28")

    def test_m09_a_device_token_carrying_ack_never_reaches_the_mesh(
            self, handler, store):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 9, "code_string": "ERR_BAD_PACKET"})))
        self._reply(handler)
        assert self._one(store)["reason"] == "ERR_BAD_PACKET"   # stored
        (text,) = _drain(handler)
        assert "ack" not in text.casefold() and "companion error" in text

    @pytest.mark.parametrize("token,stored", [
        ("E" * 40, "E" * 40), ("E" * 41, "companion error")])
    def test_m46_reason_token_length_bound(self, handler, store, token, stored):
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 9, "code_string": token})))
        self._reply(handler)
        assert self._one(store)["reason"] == stored



class TestR1cReviewR1(_Base):
    def _reply(self, handler, dest="p3"):
        return asyncio.run(handler._send_message(
            "hi", destination=dest,
            reply_ctx={"contact": dest, "origin": "moc3"}))

    def test_short_hex_query_names_the_six_char_rule(self, handler, store):
        sent = AsyncMock()
        self._wire(handler, sent, contacts=[P4])
        assert self._reply(handler, dest="7eb0") is False
        sent.assert_not_called()
        row = self._one(store)
        assert row["status"] == "no_contact"
        assert row["reason"] == "hex address under 6 chars"
        (text,) = _drain(handler)
        assert "at least 6 hex characters" in text

    def test_a_short_name_like_query_keeps_the_plain_notice(self, handler, store):
        self._wire(handler, AsyncMock(), contacts=[P4])
        self._reply(handler, dest="zz")
        (text,) = _drain(handler)
        assert "6 hex" not in text and "no MeshCore contact matching 'zz'" in text
        assert "@mt:" not in text          # from the mesh: keep it short

    def test_an_rns_sender_learns_how_a_meshtastic_node_is_written_to(
            self, handler, store):
        self._wire(handler, AsyncMock(), contacts=[P4])
        asyncio.run(handler._send_message(
            "hi", destination="zz", reply_ctx={
                "contact": "zz", "origin": "872ea45d",
                "requester": {"leg": "rns", "lxmf": "872ea45d" + "0" * 24,
                              "relayed": False, "via": None}}))
        (text,) = _drain(handler)
        assert "'zz'" in text and "@mt:name" in text
        assert "ack" not in text.lower()


class TestR1cNoticeMetadataStaysExternal(_Base):
    def test_resolved_contact_never_rides_the_notice_metadata(
            self, handler, store):
        self._wire(handler, _ok(12), contacts=[P4])
        asyncio.run(handler._send_message(
            "hi", destination="meshanchor",
            reply_ctx={"contact": "meshanchor", "origin": "moc3"}))
        asyncio.run(handler._on_ack(SimpleNamespace(
            payload={"code": ack_code_hex(bytes([0, 0, 0, 12]))})))
        msgs = []
        while not handler._message_queue.empty():
            msgs.append(handler._message_queue.get_nowait())
        assert msgs
        for m in msgs:
            meta = m.metadata["dm_reply_notice"]
            assert not [k for k in meta if str(k).startswith("_dm_")], meta
            assert meta == {"contact": "meshanchor", "origin": "moc3"}
            assert "dm_refusal" not in m.metadata    # it was tried: always told
