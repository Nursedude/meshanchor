"""Directed-DM reply leg (prototype 2026-08-28).

Pins the syn/ack contract: an "@<contact> <text>" reply arriving over the
bridge becomes a MeshCore DM (never a channel broadcast), its path ACK is
correlated back into a [MC:reply] notice, a bad address gets a negative notice
instead of a silent void, and both loop guards still outrank the DM parse —
MeshCore-origin echoes must never re-enter MeshCore as DMs either.
"""

import threading
from queue import Full, Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.meshcore_dm_reply import (
    PendingDmAcks,
    RecentTextDedup,
    ack_code_hex,
    parse_directed_reply,
)
from gateway.meshcore_bridge_mixin import MeshCoreBridgeMixin


# ── the parser ──

class TestParseDirectedReply:
    def test_plain_at_reply(self):
        r = parse_directed_reply("@CME1 thanks, copy that")
        assert r.contact_query == "CME1"
        assert r.reply_text == "thanks, copy that"
        assert r.origin_label == ""

    def test_peels_wire_tags_and_captures_mesh_sender(self):
        r = parse_directed_reply("[RNS:627f] [meshtastic ch2:!abc123] @p4 wx?")
        assert r.contact_query == "p4"
        assert r.reply_text == "wx?"
        assert r.origin_label == "!abc123"

    def test_mesh_bridge_tag_form_captures_sender(self):
        r = parse_directed_reply("[Mesh:KH6ABC] @CME1 aloha")
        assert r.origin_label == "KH6ABC"

    def test_non_reply_is_none(self):
        assert parse_directed_reply("just chatting about @things") is None
        assert parse_directed_reply("[RNS:627f] plain text") is None
        assert parse_directed_reply("") is None
        assert parse_directed_reply(None) is None

    def test_bare_at_name_without_text_is_none(self):
        assert parse_directed_reply("@CME1") is None
        assert parse_directed_reply("@CME1   ") is None

    def test_email_like_token_is_not_a_reply(self):
        assert parse_directed_reply("mail me user@example.com ok") is None

    def test_tag_peeling_is_bounded(self):
        content = "[a] " * 10 + "@CME1 hi"
        # More tags than the bound: the parse honestly fails closed (falls
        # through to the channel path) rather than looping.
        assert parse_directed_reply(content) is None

    def test_pubkey_prefix_address(self):
        r = parse_directed_reply("@4802ed93 got your message")
        assert r.contact_query == "4802ed93"


# ── the pending-ack registry ──

@pytest.fixture
def clock(monkeypatch):
    """Drive PendingDmAcks' monotonic clock by hand."""
    import gateway.meshcore_dm_reply as mod
    now = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
    return now


class TestPendingDmAcks:
    def test_register_and_match_is_delivered_once(self, clock):
        p = PendingDmAcks()
        assert p.register("AB12", {"contact": "CME1"}, timeout_s=30) == []
        clock[0] += 4
        m = p.match("ab12")
        assert m.kind == "delivered" and m.ctx == {"contact": "CME1"}
        assert m.elapsed_s == pytest.approx(4)
        assert p.match("ab12") is None            # claimed once

    def test_unknown_code_matches_nothing(self, clock):
        p = PendingDmAcks()
        assert p.match("deadbeef") is None
        assert p.match("") is None

    # BIC-2 MA slice 1 (operator 12-11, Q9): a window that closes is an
    # OUTCOME, never a silent age-out.
    def test_a_closed_window_is_reported_once_as_no_ack_seen(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"contact": "x"}, timeout_s=5)
        clock[0] += 4
        assert p.expire() == []                   # still waiting
        clock[0] += 2
        out = p.expire()
        assert [o.kind for o in out] == ["no_ack_seen"]
        assert out[0].ctx == {"contact": "x"} and out[0].window_s == 5
        assert p.expire() == []                   # reported once
        assert len(p) == 0

    def test_an_ack_after_the_window_is_a_late_delivery(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"contact": "x"}, timeout_s=5)
        clock[0] += 6
        assert [o.kind for o in p.expire()] == ["no_ack_seen"]
        clock[0] += 3
        m = p.match("aa")
        assert m.kind == "late" and m.elapsed_s == pytest.approx(9)
        assert p.match("aa") is None              # claimed once

    def test_an_ack_past_the_deadline_but_before_the_sweep_is_late(self, clock):
        # the window is the claim: past it, a match is late whether or not
        # the sweep has run yet -- and the sweep must not then ALSO say
        # "no ack seen" for a DM that was already answered
        p = PendingDmAcks()
        p.register("aa", {"contact": "x"}, timeout_s=5)
        clock[0] += 7
        assert p.match("aa").kind == "late"
        assert p.expire() == []

    def test_the_late_ring_is_bounded(self, clock):
        p = PendingDmAcks(late_keep=2)
        for c in ("a1", "a2", "a3"):
            p.register(c, {"c": c}, timeout_s=2)
        clock[0] += 3
        assert len(p.expire()) == 3
        assert p.match("a1") is None              # oldest forgotten
        assert p.match("a3").kind == "late"

    # Q10: the companion's own ack table is 8 slots, overwritten in SEND
    # order (MeshCore companion MyMesh.h expected_ack_table). A 9th watch
    # makes the oldest SEND unconfirmable -- say so, never "no ack seen".
    def test_default_cap_is_the_radio_ack_table(self):
        from gateway.meshcore_dm_reply import RADIO_ACK_TABLE_SLOTS
        assert RADIO_ACK_TABLE_SLOTS == 8
        assert PendingDmAcks()._max == RADIO_ACK_TABLE_SLOTS

    def test_overflow_overwrites_the_oldest_send_not_the_earliest_deadline(self, clock):
        p = PendingDmAcks(max_pending=2)
        p.register("a1", {"n": 1}, timeout_s=60)   # oldest send, LATEST deadline
        clock[0] += 1
        p.register("a2", {"n": 2}, timeout_s=5)
        clock[0] += 1
        out = p.register("a3", {"n": 3}, timeout_s=30)
        assert [(o.kind, o.ctx) for o in out] == [("overwritten", {"n": 1})]
        assert p.match("a1") is None              # gone, not late
        assert p.match("a2").kind == "delivered"
        assert p.match("a3").kind == "delivered"

    def test_an_overwritten_watch_is_never_also_reported_expired(self, clock):
        p = PendingDmAcks(max_pending=1)
        p.register("a1", {"n": 1}, timeout_s=5)
        p.register("a2", {"n": 2}, timeout_s=50)
        clock[0] += 10
        assert p.expire() == []

    # review r1 (12-11) I1: the radio's table advances on EVERY DM send --
    # unwatched, acked and expired ones too -- not only on pending watches.
    def test_any_dm_send_advances_the_radio_table(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=60)
        for _ in range(7):
            assert p.note_send() == []
        out = p.note_send()                       # 8th later send
        assert [(o.kind, o.ctx) for o in out] == [("overwritten", {"n": 1})]
        assert p.match("aa") is None

    def test_a_settled_watch_is_not_reported_overwritten(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=60)
        assert p.match("aa").kind == "delivered"
        assert [o for _ in range(9) for o in p.note_send()] == []

    # review r1 I2: one code registered twice -- the radio cannot tell the
    # two sends apart, so the older watch is unconfirmable, never dropped.
    def test_reregistering_a_live_code_reports_the_old_watch(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=60)
        out = p.register("aa", {"n": 2}, timeout_s=60)
        assert [(o.kind, o.ctx) for o in out] == [("overwritten", {"n": 1})]
        assert p.match("aa").ctx == {"n": 2}

    def test_reregistering_a_closed_code_clears_its_late_entry(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=2)
        clock[0] += 3
        assert len(p.expire()) == 1
        p.register("aa", {"n": 2}, timeout_s=60)
        assert p.match("aa").ctx == {"n": 2}
        assert p.match("aa") is None              # no stale late "✓"

    def test_ack_code_hex_shapes(self):
        assert ack_code_hex(b"\x48\x02\xed\x93") == "4802ed93"
        assert ack_code_hex("4802ED93") == "4802ed93"
        assert ack_code_hex(None) == ""
        assert ack_code_hex(12345) == ""


# ── the dedup window ──

class TestRecentTextDedup:
    def test_second_copy_inside_window_is_seen(self):
        d = RecentTextDedup(window_s=60)
        assert d.seen("CME1", "hi") is False
        assert d.seen("CME1", "hi") is True
        assert d.seen("CME1", "different") is False
        assert d.seen("other", "hi") is False

    def test_copy_outside_window_is_fresh(self, monkeypatch):
        import gateway.meshcore_dm_reply as mod
        now = [50.0]
        monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
        d = RecentTextDedup(window_s=60)
        assert d.seen("CME1", "hi") is False
        now[0] += 120
        assert d.seen("CME1", "hi") is False


# ── the mixin routing leg ──

class _Host(MeshCoreBridgeMixin):
    """Minimal host: just the attrs _process_bridge_to_meshcore touches."""
    # The real host (RNSMeshtasticBridge) gets the BIC-2 leg derivation
    # from BridgeSendMixin; the mixin's egress names its leg with it.
    from gateway.bridge_send_mixin import BridgeSendMixin as _BSM
    _leg_source = staticmethod(_BSM._leg_source)

    def __init__(self, dm_replies_enabled=True, target_channel=1):
        self.config = SimpleNamespace(
            meshcore=SimpleNamespace(
                dm_replies_enabled=dm_replies_enabled,
                bridge_target_channel=target_channel,
            ),
            meshtastic_reemit=None,
        )
        self.stats = {'errors': 0}
        self._stats_lock = threading.Lock()
        self.health = MagicMock()
        self._meshcore_handler = MagicMock()
        self._meshcore_handler.send_text = MagicMock(return_value=True)

    def _requeue_failed_message(self, msg, dest):
        return False


def _msg(content, source_network="rns", source_address="627fabcd"):
    # RNS ingress always marks verification (_on_lxmf_receive); since 1d Q7
    # an unmarked RNS @-request is refused, so these routing pins carry it
    return SimpleNamespace(
        source_network=source_network,
        source_address=source_address,
        content=content,
        is_broadcast=True,
        metadata=({"source_verified": True} if source_network == "rns"
                  else {}),
        via_internet=False,
    )


class TestMixinDmReplyRouting:
    def test_at_reply_goes_as_dm_not_channel(self):
        h = _Host()
        h._process_bridge_to_meshcore(
            _msg("[meshtastic ch2:!abc123] @CME1 copy that"))
        h._meshcore_handler.send_text.assert_called_once()
        args, kwargs = h._meshcore_handler.send_text.call_args
        assert args[1] == "CME1"                      # DM destination
        assert args[0] == "[RNS:!abc123] copy that"   # origin carried, tags gone
        assert kwargs["reply_ctx"] == {
            "contact": "CME1", "origin": "!abc123",
            # 1d: who asked — relayed by a gateway (Meshtastic sender tag)
            "requester": {"leg": "rns", "lxmf": "627fabcd", "relayed": True,
                          "via": "meshtastic"}}
        assert h.stats.get('meshcore_dm_reply_tx') == 1

    def test_non_reply_still_goes_to_channel(self):
        h = _Host()
        h._process_bridge_to_meshcore(_msg("plain chatter"))
        args, _ = h._meshcore_handler.send_text.call_args
        assert args[1] is None                        # broadcast
        assert args[2] == 1                           # configured slot

    def test_kill_switch_restores_channel_path(self):
        h = _Host(dm_replies_enabled=False)
        h._process_bridge_to_meshcore(_msg("@CME1 hello"))
        args, _ = h._meshcore_handler.send_text.call_args
        assert args[1] is None

    def test_meshcore_origin_echo_never_becomes_a_dm(self):
        """Split-horizon outranks the DM parse: a MeshCore-origin round-trip
        containing an @-shape must not be re-injected as a DM."""
        h = _Host()
        h._process_bridge_to_meshcore(_msg("[MC:p4] @CME1 hi"))
        h._meshcore_handler.send_text.assert_not_called()
        assert h.stats.get('meshcore_bridge_echo_loop_drop') == 1

    def test_duplicate_relay_copy_is_deduped(self):
        h = _Host()
        h._process_bridge_to_meshcore(
            _msg("[meshtastic ch2:!abc123] @CME1 copy", source_address="627f"))
        h._process_bridge_to_meshcore(
            _msg("[meshtastic ch2:!abc123] @CME1 copy", source_address="58ce"))
        assert h._meshcore_handler.send_text.call_count == 1
        assert h.stats.get('meshcore_dm_reply_dedup_drop') == 1

    def test_dm_text_truncated_to_160_bytes(self):
        h = _Host()
        h._process_bridge_to_meshcore(_msg("@CME1 " + "x" * 400))
        args, _ = h._meshcore_handler.send_text.call_args
        assert len(args[0].encode('utf-8')) <= 160

    def test_reemit_owned_source_reply_still_becomes_a_dm(self):
        """THE first-field-test miss (2026-08-28): the operator's reply came
        from a reemit-owned gateway identity, the reemit-deferral guard ran
        before the DM parse, and the reply broadcast on the bridge channel.
        The DM parse now outranks the deferral."""
        owned = "32ee84c3e0d18def4dee1ab39c02db2a"
        h = _Host()
        h.config.meshtastic_reemit = SimpleNamespace(
            enabled=True, source_identities=[owned])
        h._process_bridge_to_meshcore(_msg(
            "[meshtastic ch2:!b29fa244] @CME1 hi",
            source_address=owned))
        h._meshcore_handler.send_text.assert_called_once()
        args, kwargs = h._meshcore_handler.send_text.call_args
        assert args[1] == "CME1"
        assert kwargs["reply_ctx"]["origin"] == "!b29fa244"

    def test_reemit_owned_non_reply_still_defers(self):
        """The reply-doubling guard must keep working for ordinary owned-
        source traffic — only ADDRESSED replies outrank it."""
        owned = "32ee84c3e0d18def4dee1ab39c02db2a"
        h = _Host()
        h.config.meshtastic_reemit = SimpleNamespace(
            enabled=True, source_identities=[owned])
        h._process_bridge_to_meshcore(_msg(
            "[meshtastic ch2:!b29fa244] plain chatter",
            source_address=owned))
        h._meshcore_handler.send_text.assert_not_called()
        assert h.stats.get('meshcore_bridge_reemit_dedup_drop') == 1


# ── the reemit bridge's matching skip ──

class TestReemitDirectedReplySkip:
    OWNED = "32ee84c3e0d18def4dee1ab39c02db2a"

    def _bridge(self, handler, meshcore_config=None):
        from gateway.config import MeshtasticReemitConfig
        from gateway.meshtastic_reemit_bridge import MeshtasticReemitBridge
        cfg = MeshtasticReemitConfig(
            enabled=True, source_identities=[self.OWNED], target_channel=1)
        b = MeshtasticReemitBridge(cfg, handler_getter=lambda: handler,
                                   meshcore_config=meshcore_config)
        b.start()
        return b

    def test_directed_reply_is_skipped_not_reemitted(self):
        handler = MagicMock()
        handler.send_text = MagicMock(return_value=True)
        b = self._bridge(handler)
        ok = b.on_lxmf_message(
            self.OWNED, "[meshtastic ch2:!b29fa244] @CME1 hi")
        assert ok is False
        handler.send_text.assert_not_called()
        assert b.stats["skipped_directed_reply"] == 1

    def test_kill_switch_off_restores_channel_reemit(self):
        """Disabling dm_replies must restore old behavior at BOTH legs —
        the reemit skip honors the same flag as the DM leg."""
        handler = MagicMock()
        handler.send_text = MagicMock(return_value=True)
        b = self._bridge(handler, meshcore_config=SimpleNamespace(
            dm_replies_enabled=False))
        ok = b.on_lxmf_message(
            self.OWNED, "[meshtastic ch2:!b29fa244] @CME1 hi")
        assert ok is True
        handler.send_text.assert_called_once()

    def test_non_reply_still_reemits(self):
        handler = MagicMock()
        handler.send_text = MagicMock(return_value=True)
        b = self._bridge(handler)
        ok = b.on_lxmf_message(
            self.OWNED, "[meshtastic ch2:!b29fa244] plain chatter")
        assert ok is True
        handler.send_text.assert_called_once()


# ── handler-side ack correlation (thin methods, isolated instance) ──

def _bare_handler():
    """MeshCoreHandler without __init__ — only the attrs the ack path uses."""
    from gateway.meshcore_handler import MeshCoreHandler
    h = MeshCoreHandler.__new__(MeshCoreHandler)
    h.stats = {}
    h._stats_lock = threading.Lock()
    h._dm_acks = PendingDmAcks()
    h._message_queue = Queue(maxsize=10)
    h._message_callback = None
    return h


class TestHandlerAckCorrelation:
    def test_watch_then_ack_emits_confirmed_notice(self):
        import asyncio
        h = _bare_handler()
        send_evt = SimpleNamespace(payload={
            "expected_ack": b"\x48\x02\xed\x93", "suggested_timeout": 2970})
        h._register_dm_ack_watch(send_evt, "CME1",
                                 {"contact": "CME1", "origin": "!abc123"})
        assert h.stats.get('meshcore_dm_ack_watch') == 1
        ack_evt = SimpleNamespace(payload={"code": "4802ed93"})
        asyncio.run(h._on_ack(ack_evt))
        assert h.stats.get('meshcore_dm_ack_confirmed') == 1
        notice = h._message_queue.get_nowait()
        assert "✓" in notice.content and "CME1" in notice.content
        assert notice.source_address == "reply"     # bridges as [MC:reply] — never "ack": bots trigger on it (2026-08-29)
        assert notice.source_network == "meshcore"  # split-horizon safe

    def test_unmatched_ack_is_counted_but_emits_nothing(self):
        import asyncio
        h = _bare_handler()
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "deadbeef"})))
        assert h.stats.get('meshcore_acks') == 1
        assert h._message_queue.empty()

    def test_send_result_without_expected_ack_is_witnessed_not_watched(self):
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload={}), "CME1",
                                 {"contact": "CME1", "origin": "x"})
        assert h.stats.get('meshcore_dm_ack_unwatchable') == 1
        assert len(h._dm_acks) == 0

    # ── BIC-2 MA slice 1a (operator 12-11): every watched DM ends in an
    # outcome on the requester's mesh. Notices never contain "ack": mesh
    # auto-responders trigger on it (the 2026-08-29 bounce, see
    # _emit_dm_notice). ──

    @staticmethod
    def _notices(h):
        out = []
        while not h._message_queue.empty():
            out.append(h._message_queue.get_nowait().content)
        return out

    def _watch(self, h, code=b"\x48\x02\xed\x93", timeout_ms=2000):
        h._register_dm_ack_watch(
            SimpleNamespace(payload={"expected_ack": code,
                                     "suggested_timeout": timeout_ms}),
            "CME1", {"contact": "CME1", "origin": "!abc123"})

    def test_a_closed_window_tells_the_requester(self, clock):
        h = _bare_handler()
        self._watch(h)                            # window = 3 x 2 s
        clock[0] += 5
        h._sweep_dm_acks()
        assert self._notices(h) == []
        clock[0] += 2
        h._sweep_dm_acks()
        (text,) = self._notices(h)
        assert text.startswith("✗") and "CME1" in text
        assert "may still have arrived" in text   # unknown, never "failed"
        assert "ack" not in text.lower() and "fail" not in text.lower()
        assert h.stats.get("meshcore_dm_ack_expired") == 1
        h._sweep_dm_acks()
        assert self._notices(h) == []             # once

    def test_a_late_receipt_corrects_the_requester(self, clock):
        import asyncio
        h = _bare_handler()
        self._watch(h)
        clock[0] += 7
        h._sweep_dm_acks()
        self._notices(h)
        clock[0] += 3
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "4802ed93"})))
        (text,) = self._notices(h)
        assert text.startswith("✓") and "CME1" in text and "late" in text
        assert "ack" not in text.lower()
        assert h.stats.get("meshcore_dm_ack_late") == 1
        assert h.stats.get("meshcore_dm_ack_confirmed") is None

    def test_an_overwritten_watch_says_it_cannot_be_confirmed(self, clock):
        h = _bare_handler()
        for i in range(9):                        # radio table holds 8
            self._watch(h, code=bytes([0, 0, 0, i]))
        (text,) = self._notices(h)
        assert text.startswith("?") and "CME1" in text
        assert "ack" not in text.lower()
        assert h.stats.get("meshcore_dm_ack_overwritten") == 1

    def test_outcome_log_lines_carry_no_message_text(self, clock, caplog):
        import asyncio
        import logging
        h = _bare_handler()
        with caplog.at_level(logging.INFO, logger="gateway"):
            self._watch(h)
            clock[0] += 1
            asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "4802ed93"})))
        lines = [r.getMessage() for r in caplog.records
                 if r.levelno >= logging.INFO]
        assert any("delivered" in ln and "4802ed93" in ln for ln in lines), lines

    def test_the_run_loop_sweeps_every_iteration(self):
        import asyncio
        from unittest.mock import AsyncMock
        h = _bare_handler()
        h._stop_event = threading.Event()
        h._connected = True
        h._session_up_since = None
        h._process_outbound = AsyncMock()
        h._poll_channel_messages = AsyncMock()
        waits = []

        async def bounded_wait(_s):
            # the SECOND exit: on code that never sweeps, the loop must end
            # and the test fail -- not spin until the OOM killer takes a
            # live daemon with it (12-11: nomadnet was killed that way)
            waits.append(1)
            if len(waits) >= 5:
                h._stop_event.set()
        h._async_wait = bounded_wait
        calls = []

        def sweep():
            calls.append(1)
            if len(calls) == 2:
                h._stop_event.set()
        h._sweep_dm_acks = sweep
        asyncio.run(h._async_run())
        assert len(calls) == 2

    def test_notice_on_full_queue_leaves_a_witness(self):
        h = _bare_handler()
        h._message_queue = Queue(maxsize=1)
        h._message_queue.put_nowait("occupied")
        h._emit_dm_notice("✗ test", {"contact": "c", "origin": "o"})
        assert h.stats.get('meshcore_dm_notice_dropped_full') == 1


class TestMeshtasticNodeIdExclusion:
    """'@!hex' is Meshtastic addressing — the DM leg must not claim it
    (2026-08-29: every such parse was a guaranteed-✗ notice per bot ack)."""

    def test_bang_prefixed_target_is_not_a_directed_reply(self):
        assert parse_directed_reply("@!b29fa244 Testing 1,2,3") is None

    def test_bang_target_after_wire_tags_is_not_claimed(self):
        assert parse_directed_reply(
            "[RNS:!a2e95ba4] @!b29fa244 hi there") is None

    def test_plain_name_target_still_parses(self):
        r = parse_directed_reply("@51d12a51 good day")
        assert r is not None and r.contact_query == "51d12a51"


class TestLabWireFilter:
    """Fleet lab plumbing (PING/ACK wire shapes) stays off MC channels —
    the hourly gateway_rt_canary ACK was fanning onto the bridge channel
    (2026-08-29). Regex-level pins for _LAB_WIRE_RE."""

    def _re(self):
        from gateway.meshcore_bridge_mixin import _LAB_WIRE_RE
        return _LAB_WIRE_RE

    def test_canary_ack_matches(self):
        assert self._re().match("ACK seq=1788031382 orig=canary-mesh")

    def test_tracer_ping_matches(self):
        assert self._re().match("PING seq=42 from=lab-tracer")

    def test_wire_tagged_canary_matches(self):
        assert self._re().match("[RNS:3dfbdb5d] ACK seq=1788031382 orig=canary-mesh")

    def test_human_text_mentioning_ack_does_not_match(self):
        assert self._re().match("ack") is None
        assert self._re().match("ACK-ACK! that was fast") is None
        assert self._re().match("did you get my ACK seq question?") is None

    def test_dm_reply_to_lab_shape_not_matched(self):
        assert self._re().match("@51d12a51 ACK seq stuff") is None


# ── review r1 I1 through the REAL send path: an unwatched DM still
# occupies a slot in the companion's 8-slot ack table ──

class TestUnwatchedSendsAdvanceTheRadioTable:
    @pytest.fixture
    def handler(self):
        from unittest.mock import MagicMock
        from gateway import delivery_counters as dc
        from gateway.meshcore_handler import MeshCoreHandler
        from utils import tx_guard
        config = SimpleNamespace(
            meshcore=SimpleNamespace(
                enabled=True, device_path='/dev/null', baud_rate=115200,
                connection_type='serial', tcp_host='localhost', tcp_port=4000,
                auto_fetch_messages=True, bridge_channels=True,
                bridge_dms=True, simulation_mode=True,
                channel_poll_interval_sec=5),
            meshtastic=SimpleNamespace(host='localhost', port=4403),
        )
        dc._reset_singleton_for_tests()
        dc.get_singleton()._reset_for_tests()
        h = MeshCoreHandler(
            config=config, node_tracker=MagicMock(), health=MagicMock(),
            stop_event=threading.Event(), stats={'errors': 0},
            stats_lock=threading.Lock(), message_queue=Queue(maxsize=100))
        with tx_guard.allow_meshcore_egress():
            yield h
        dc._reset_singleton_for_tests()

    def test_eight_unwatched_dms_make_a_watch_unconfirmable(self, handler):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        n = [0]

        async def send_msg(contact, text):
            n[0] += 1
            return SimpleNamespace(is_error=lambda: False, payload={
                "expected_ack": bytes([0, 0, 0, n[0]]),
                "suggested_timeout": 60000})
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(
            payload=[{"public_key": b"\xab\xcd", "adv_name": "p3"}]))
        cmds.send_msg = send_msg
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)
        asyncio.run(handler._send_message(
            "hi", destination="p3", reply_ctx={"contact": "p3", "origin": "o"}))
        for _ in range(8):
            asyncio.run(handler._send_message("plain", destination="p3"))
        texts = []
        while not handler._message_queue.empty():
            texts.append(handler._message_queue.get_nowait().content)
        assert [t[0] for t in texts] == ["?"], texts
        assert handler.stats.get("meshcore_dm_ack_overwritten") == 1


# ── Fable r2 (12-11) folds ──

ACK_NAMES = [("Jack", "!abc123"), ("p3", "Mack"), ("BlackSand", "KH6ACK")]


class TestNoticeNamesNeverCarryAck:
    """Operator 12-11: a contact/origin name containing "ack" is WITHHELD
    from mesh notices (a third-party auto-responder answers on "ack";
    its exact trigger rule is unknown, so no partial defang)."""

    def test_notice_name_withholds_only_ack_names(self):
        from gateway.meshcore_dm_reply import notice_name
        assert notice_name("CME1") == "CME1"
        for n in ("Jack", "MACK", "KH6ACK", "ack"):
            out = notice_name(n)
            assert "ack" not in out.lower() and "withheld" in out

    @pytest.mark.parametrize("contact,origin", ACK_NAMES)
    def test_every_outcome_variant(self, clock, contact, origin):
        import asyncio
        h = _bare_handler()
        ctx = {"contact": contact, "origin": origin}
        ev = lambda c: SimpleNamespace(payload={"expected_ack": c,
                                                "suggested_timeout": 2000})
        h._register_dm_ack_watch(ev(b"\x00\x00\x00\x01"), contact, ctx)
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        h._register_dm_ack_watch(ev(b"\x00\x00\x00\x02"), contact, ctx)
        clock[0] += 7
        h._sweep_dm_acks()                                       # ✗
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000002"})))  # late ✓
        for i in range(3, 12):                                   # ? overwritten
            h._register_dm_ack_watch(ev(bytes([0, 0, 0, i])), contact, ctx)
        h._notice_dm_refused(contact, "no_event_received", ctx)
        texts = []
        while not h._message_queue.empty():
            texts.append(h._message_queue.get_nowait().content)
        assert {t[0] for t in texts} >= {"✓", "✗", "?"}, texts
        for t in texts:
            assert "ack" not in t.lower(), t

    def test_the_emit_chokepoint_refuses_ack_text_loudly(self, caplog):
        import logging
        h = _bare_handler()
        with caplog.at_level(logging.WARNING):
            h._emit_dm_notice("✓ Jack received it", {"contact": "Jack"})
        assert h._message_queue.empty()
        assert h.stats.get("meshcore_dm_notice_withheld_ack") == 1
        assert any(r.levelno == logging.WARNING for r in caplog.records)


class TestR2RegistryPins:
    def test_an_ack_exactly_at_the_deadline_is_delivered(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=5)
        clock[0] += 5
        assert p.expire() == []
        assert p.match("aa").kind == "delivered"

    def test_the_window_floor_is_two_seconds(self, clock):
        p = PendingDmAcks()
        p.register("aa", {"n": 1}, timeout_s=0.1)
        clock[0] += 1.5
        assert p.expire() == []
        clock[0] += 1
        assert [o.window_s for o in p.expire()] == [2.0]

    def test_a_bad_ctx_changes_nothing(self, clock):
        p = PendingDmAcks(max_pending=1)
        p.register("aa", {"n": 1}, timeout_s=60)
        with pytest.raises((TypeError, ValueError)):
            p.register("bb", 42, timeout_s=60)
        assert p.match("aa").kind == "delivered"   # not silently overwritten

    def test_docstring_states_the_late_correction(self):
        doc = PendingDmAcks.__doc__
        assert "exactly one" not in doc
        assert "late correction" in doc


class TestR2MixinPins:
    def test_unwatchable_sends_still_count_slots(self, clock):
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": 60000}),
            "CME1", {"contact": "CME1", "origin": "o"})
        for _ in range(8):
            h._register_dm_ack_watch(SimpleNamespace(payload={}), "CME1",
                                     {"contact": "CME1", "origin": "o"})
        texts = [h._message_queue.get_nowait().content
                 for _ in range(h._message_queue.qsize())]
        assert [t[0] for t in texts] == ["?"]

    def test_a_watch_that_raises_is_witnessed_and_still_counted(self, caplog):
        import logging
        h = _bare_handler()
        with caplog.at_level(logging.WARNING):
            h._register_dm_ack_watch(SimpleNamespace(payload={
                "expected_ack": b"\x00\x00\x00\x01",
                "suggested_timeout": float("inf")}), "CME1",
                {"contact": "CME1", "origin": "o"})
        # inf is not a usable timeout: fall back, still watched
        assert len(h._dm_acks) == 1

    def test_one_bad_outcome_does_not_drop_the_rest(self, clock, caplog):
        import logging
        h = _bare_handler()
        for i in range(3):
            h._register_dm_ack_watch(SimpleNamespace(payload={
                "expected_ack": bytes([0, 0, 0, i + 1]),
                "suggested_timeout": 1000}), "CME1",
                {"contact": "CME1", "origin": "o"})
        real = h._emit_dm_notice
        boom = [True]

        def flaky(text, ctx):
            if boom[0]:
                boom[0] = False
                raise RuntimeError("one-shot")
            real(text, ctx)
        h._emit_dm_notice = flaky
        clock[0] += 10
        with caplog.at_level(logging.WARNING):
            h._sweep_dm_acks()
        assert h.stats.get("meshcore_dm_ack_expired") == 3
        assert h._message_queue.qsize() == 2
        assert h.stats.get("meshcore_dm_outcome_report_error") == 1

    def test_the_run_loop_sweeps_while_disconnected(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        h = _bare_handler()
        h._stop_event = threading.Event()
        h._connected = False
        h._reconnect = MagicMock()
        h._reconnect.should_retry.return_value = False
        h._reconnect.config.max_delay = 0
        waits = []

        async def bounded_wait(_s):
            waits.append(1)
            if len(waits) >= 3:
                h._stop_event.set()
        h._async_wait = bounded_wait
        calls = []
        h._sweep_dm_acks = lambda: calls.append(1)
        asyncio.run(h._async_run())
        assert len(calls) >= 2

    def test_no_message_text_in_any_info_line(self, clock, caplog):
        import asyncio
        import logging
        h = _bare_handler()
        with caplog.at_level(logging.INFO):
            h._register_dm_ack_watch(SimpleNamespace(payload={
                "expected_ack": b"\x00\x00\x00\x01",
                "suggested_timeout": 1000}), "CME1",
                {"contact": "CME1", "origin": "o", "text": "zebra-secret"})
            asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert infos and not any("zebra-secret" in m for m in infos), infos


# ── Fable r3 (12-11) folds: ONE witnessed-swallow seam ──
#
# Same defect kind twice (r2, r3): a swallow with no witness. The seam:
# every outcome report goes through _report_dm_outcomes, every swallow
# through _dm_witness_error (WARNING + counter). This table is the pin —
# a new swallow site must appear here or a reviewer should ask why.

def _warns(caplog):
    import logging
    return [r for r in caplog.records if r.levelno == logging.WARNING]


class TestEverySwallowIsWitnessed:
    def _ack_report_raises(self, h, clock):
        import asyncio
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": 1000}),
            "CME1", {"contact": "CME1", "origin": "o"})
        h._emit_dm_notice = MagicMock(side_effect=RuntimeError("emit broke"))
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        return "meshcore_dm_outcome_report_error"

    def _register_raises(self, h, clock):
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": 1000}),
            "CME1", 42)                                # non-mapping ctx
        assert h._dm_acks._sends == 1                  # slot still counted, once
        return "meshcore_dm_ack_watch_error"

    def _sweep_raises(self, h, clock):
        h._dm_acks.expire = MagicMock(side_effect=RuntimeError("x"))
        h._sweep_dm_acks()
        return "meshcore_dm_ack_sweep_error"

    def _count_raises(self, h, clock):
        h._dm_acks.note_send = MagicMock(side_effect=RuntimeError("x"))
        h._note_unwatched_dm_send()
        return "meshcore_dm_ack_count_error"

    def _emit_internal_raises(self, h, clock, monkeypatch):
        import gateway.meshcore_dm_ack_mixin as mx
        monkeypatch.setattr(mx, "CanonicalMessage",
                            MagicMock(side_effect=RuntimeError("ctor broke")))
        h._emit_dm_notice("✓ CME1 received the reply from o", {"contact": "CME1"})
        return "meshcore_dm_notice_error"

    def _callback_raises(self, h, clock):
        h._message_callback = MagicMock(side_effect=RuntimeError("cb"))
        h._emit_dm_notice("✓ CME1 received the reply from o", {"contact": "CME1"})
        return "meshcore_dm_notice_callback_error"

    def _refused_raises(self, h, clock):
        h._emit_dm_notice = MagicMock(side_effect=RuntimeError("emit broke"))
        h._notice_dm_refused("CME1", "timeout", {"contact": "CME1"})
        return "meshcore_dm_notice_error"

    @pytest.mark.parametrize("site", [
        "_ack_report_raises", "_register_raises", "_sweep_raises",
        "_count_raises", "_emit_internal_raises", "_callback_raises",
        "_refused_raises"])
    def test_site_leaves_warning_and_counter(self, site, clock, caplog,
                                             monkeypatch):
        import logging
        h = _bare_handler()
        fn = getattr(self, site)
        with caplog.at_level(logging.DEBUG):
            if site == "_emit_internal_raises":
                stat = fn(h, clock, monkeypatch)
            else:
                stat = fn(h, clock)
        assert h.stats.get(stat) == 1, (site, h.stats)
        assert _warns(caplog), (site, [r.getMessage() for r in caplog.records])


class TestR3AckPins:
    def test_backstop_is_case_insensitive(self):
        h = _bare_handler()
        h._emit_dm_notice("✓ KH6ACK received it", {"contact": "x"})
        assert h._message_queue.empty()
        assert h.stats.get("meshcore_dm_notice_withheld_ack") == 1

    def test_refused_notice_withholds_the_name_not_the_notice(self):
        h = _bare_handler()
        h._notice_dm_refused("Jack", "ERR_CODE_X", {"contact": "Jack"}, device=True)
        (n,) = [h._message_queue.get_nowait().content]
        assert "(name withheld)" in n and "ack" not in n.lower()

    def test_an_ack_bearing_companion_error_becomes_generic(self):
        h = _bare_handler()
        h._notice_dm_refused("CME1", "ERR_CODE_BAD_PACKET", {"contact": "CME1"},
                             device=True)
        (n,) = [h._message_queue.get_nowait().content]
        assert "companion error" in n and "ack" not in n.lower()
        assert h.stats.get("meshcore_dm_notice_withheld_ack") is None

    @pytest.mark.parametrize("name", [
        "ａｃｋ", "a​ck", "a\xadck", "a\x00ck", "a\x07ck", "a\nck", "J-ack"])
    def test_names_that_normalise_to_ack_are_withheld(self, name):
        from gateway.meshcore_dm_reply import notice_name
        assert notice_name(name) == "(name withheld)"

    def test_ordinary_names_pass(self):
        from gateway.meshcore_dm_reply import notice_name
        for n in ("CME1", "p3", "!abc123", "KH6ABC", "a ck"[0:1]):
            assert notice_name(n) == n


class TestR3RegistryPins:
    def test_the_late_ring_holds_exactly_late_keep(self, clock):
        p = PendingDmAcks(late_keep=3)
        for c in ("a1", "a2", "a3"):
            p.register(c, {"c": c}, timeout_s=2)
        clock[0] += 3
        p.expire()
        assert p.match("a1").kind == "late"       # all 3 kept

    def test_a_non_finite_timeout_is_refused_untouched(self, clock):
        p = PendingDmAcks()
        for bad in (float("inf"), float("nan")):
            with pytest.raises(ValueError):
                p.register("aa", {"n": 1}, timeout_s=bad)
        assert len(p) == 0 and p._sends == 0

    def test_docstring_names_the_late_only_shape_and_undercounts(self):
        doc = PendingDmAcks.__doc__
        assert "only outcome" in doc
        assert "failed send" in doc


class TestNotFoundNoticeThroughTheSendPath(TestUnwatchedSendsAdvanceTheRadioTable):
    """Fable r3 O2: without notice_name at the contact-not-found site, the
    backstop silently eats the notice -- the requester must still hear it."""

    def test_not_found_ack_name_is_withheld_not_silenced(self, handler):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(payload=[]))
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)
        assert asyncio.run(handler._send_message(
            "hi", destination="Mack",
            reply_ctx={"contact": "Mack", "origin": "o"})) is False
        (n,) = [handler._message_queue.get_nowait().content]
        assert "(name withheld)" in n and "ack" not in n.lower()
        assert handler.stats.get("meshcore_dm_notice_withheld_ack") is None

    def test_eight_unwatched_dms_make_a_watch_unconfirmable(self, handler):
        pass   # inherited fixture only; the base class runs the real test


# ── Fable r4 (12-11) folds ──

class TestR4SeamAtTheAckEntry:
    def test_match_raising_is_witnessed(self, clock, caplog):
        import asyncio
        h = _bare_handler()
        h._dm_acks.match = MagicMock(side_effect=RuntimeError("x"))
        asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        assert h.stats.get("meshcore_dm_ack_match_error") == 1
        assert _warns(caplog)

    def test_pending_watches_at_stop_are_witnessed(self, clock, caplog):
        import asyncio
        from unittest.mock import AsyncMock
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": 60000}),
            "CME1", {"contact": "CME1", "origin": "o"})
        h._stop_event = threading.Event()
        h._connected = True
        h._session_up_since = None
        h._process_outbound = AsyncMock()
        h._poll_channel_messages = AsyncMock()

        async def one_pass(_s):
            h._stop_event.set()
        h._async_wait = one_pass
        asyncio.run(h._async_run())
        assert h.stats.get("meshcore_dm_ack_abandoned_at_stop") == 1
        assert any("abandoned" in r.getMessage() for r in _warns(caplog))


class TestR4EveryTemplateKeepsItsNotice:
    """Each outcome kind, alone, for each ack-bearing name: exactly one
    notice, name withheld, backstop never fires (r4: the SET assertion let
    the backstop eat one template's notice unseen)."""

    def _one(self, clock, kind, contact, origin):
        import asyncio
        h = _bare_handler()
        ctx = {"contact": contact, "origin": origin}
        ev = SimpleNamespace(payload={"expected_ack": b"\x00\x00\x00\x01",
                                      "suggested_timeout": 1000})
        if kind == "overwritten":
            h._register_dm_ack_watch(ev, "x", ctx)
            h._register_dm_ack_watch(ev, "x", ctx)          # same code
        else:
            h._register_dm_ack_watch(ev, "x", ctx)
            if kind in ("no_ack_seen", "late"):
                clock[0] += 5
                h._sweep_dm_acks()
                if kind == "late":
                    h._message_queue.get_nowait()
            if kind in ("delivered", "late"):
                asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        texts = [h._message_queue.get_nowait().content
                 for _ in range(h._message_queue.qsize())]
        return h, texts

    @pytest.mark.parametrize("kind", ["delivered", "late", "no_ack_seen", "overwritten"])
    @pytest.mark.parametrize("contact,origin", ACK_NAMES)
    def test_one_notice_name_withheld(self, clock, kind, contact, origin):
        h, texts = self._one(clock, kind, contact, origin)
        assert len(texts) == 1, texts
        assert "(name withheld)" in texts[0] and "ack" not in texts[0].lower()
        assert h.stats.get("meshcore_dm_notice_withheld_ack") is None

    def test_same_code_reuse_says_so(self, clock):
        h, texts = self._one(clock, "overwritten", "CME1", "o")
        assert "too many" not in texts[0] and "same" in texts[0]


class TestR4SendPathPins(TestUnwatchedSendsAdvanceTheRadioTable):
    def _wire(self, handler, send_msg):
        from unittest.mock import AsyncMock, MagicMock
        cmds = MagicMock()
        cmds.get_contacts = AsyncMock(return_value=SimpleNamespace(
            payload=[{"public_key": b"\xab\xcd", "adv_name": "p3"}]))
        cmds.send_msg = send_msg
        handler._connected = True
        handler._meshcore = MagicMock(commands=cmds)

    def test_a_refused_reply_tells_the_requester(self, handler):
        import asyncio
        from unittest.mock import AsyncMock
        # a device ERR frame: a true refusal (reader.py: code_string)
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True,
            payload={"error_code": 3, "code_string": "ERR_CODE_TABLE_FULL"})))
        asyncio.run(handler._send_message(
            "hi", destination="p3", reply_ctx={"contact": "p3", "origin": "o"}))
        (n,) = [handler._message_queue.get_nowait().content]
        assert n.startswith("✗") and "ERR_CODE_TABLE_FULL" in n

    @pytest.mark.parametrize("why", ["timeout", "no_event_received"])
    def test_a_companion_that_did_not_answer_is_unknown_not_refused(
            self, handler, why):
        # MA 1b review r3: meshcore_py returns these after the WAIT expired —
        # the command was written; the radio may have keyed
        import asyncio
        from unittest.mock import AsyncMock
        self._wire(handler, AsyncMock(return_value=SimpleNamespace(
            is_error=lambda: True, payload={"reason": why})))
        asyncio.run(handler._send_message(
            "hi", destination="p3", reply_ctx={"contact": "p3", "origin": "o"}))
        (n,) = [handler._message_queue.get_nowait().content]
        assert n.startswith("?") and "unknown whether" in n
        assert "not delivered" not in n and "ack" not in n.lower()

    def test_a_watched_send_takes_exactly_one_slot(self, handler):
        import asyncio
        n = [0]

        async def send_msg(contact, text):
            n[0] += 1
            return SimpleNamespace(is_error=lambda: False, payload={
                "expected_ack": bytes([0, 0, 0, n[0]]), "suggested_timeout": 60000})
        self._wire(handler, send_msg)
        for _ in range(3):
            asyncio.run(handler._send_message(
                "hi", destination="p3", reply_ctx={"contact": "p3", "origin": "o"}))
        assert handler._dm_acks._sends == 3

    def test_eight_unwatched_dms_make_a_watch_unconfirmable(self, handler):
        pass


class TestR4Nits:
    @pytest.mark.parametrize("name", ["Jáck", "Zäck", "JÀCK", "açk", "aćk", "acḱ", "Jåck"])
    def test_accented_ack_names_are_withheld(self, name):
        from gateway.meshcore_dm_reply import notice_name
        assert notice_name(name) == "(name withheld)"

    def test_ordinary_callsigns_still_pass(self):
        from gateway.meshcore_dm_reply import notice_name
        for n in ("WA6CK", "!abc123", "KH6ABC", "café", "12345"):
            assert notice_name(n) == n, n

    def test_name_and_reason_cannot_join_into_ack(self):
        import re
        h = _bare_handler()
        h._notice_dm_refused("Kona", "ck_timeout", {"contact": "Kona"}, device=True)
        (n,) = [h._message_queue.get_nowait().content]
        assert "ack" not in re.sub(r"[^0-9a-z]", "", n.lower())

    @pytest.mark.parametrize("t", [1e308, 10**400])
    def test_an_absurd_timeout_is_clamped_and_watched(self, clock, t):
        from gateway.meshcore_dm_ack_mixin import MAX_DM_ACK_WINDOW_S
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": t}),
            "CME1", {"contact": "CME1", "origin": "o"})
        assert len(h._dm_acks) == 1
        clock[0] += MAX_DM_ACK_WINDOW_S + 1
        h._sweep_dm_acks()
        assert h.stats.get("meshcore_dm_ack_expired") == 1


class TestR4SurvivorPins:
    @pytest.mark.parametrize("text", ["✓ ＡＣＫ received", "✓ ᴀᴄᴋ x", "✓ KH6ACK x"])
    def test_backstop_folds_before_matching(self, text):
        import unicodedata
        h = _bare_handler()
        h._emit_dm_notice(text, {"contact": "x"})
        if "ack" in unicodedata.normalize("NFKC", text).casefold():
            assert h._message_queue.empty()
            assert h.stats.get("meshcore_dm_notice_withheld_ack") == 1

    @pytest.mark.parametrize("payload", [{"expected_ack": b"\x00\x00\x00\x01"},
                                         {"expected_ack": b"\x00\x00\x00\x01",
                                          "suggested_timeout": "junk"}])
    def test_missing_or_junk_timeout_means_a_15s_window(self, clock, payload):
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload=payload), "CME1",
                                 {"contact": "CME1", "origin": "o"})
        clock[0] += 14.9
        h._sweep_dm_acks()
        assert h.stats.get("meshcore_dm_ack_expired") is None
        clock[0] += 0.2
        h._sweep_dm_acks()
        assert h.stats.get("meshcore_dm_ack_expired") == 1

    def test_a_refusal_without_reply_ctx_emits_nothing(self):
        h = _bare_handler()
        h._notice_dm_refused("CME1", "timeout", None)
        assert h._message_queue.empty()
        assert h.stats == {}          # a clean no-op, not a swallowed error


# ── Fable r5 (12-11) folds ──

def _stop_after(h, n_waits=1):
    async def w(_s):
        w.n += 1
        if w.n >= n_waits:
            h._stop_event.set()
    w.n = 0
    return w


def _loop_host(h, connected=True):
    from unittest.mock import AsyncMock
    h._stop_event = threading.Event()
    h._connected = connected
    h._session_up_since = None
    h._process_outbound = AsyncMock()
    h._poll_channel_messages = AsyncMock()
    return h


def _watch(h, code=1, t=60000):
    h._register_dm_ack_watch(SimpleNamespace(payload={
        "expected_ack": bytes([0, 0, 0, code]), "suggested_timeout": t}),
        "CME1", {"contact": "CME1", "origin": "o"})


class TestR5StopWitness:
    def test_witnessed_when_the_loop_dies_by_exception(self, clock):
        import asyncio
        from unittest.mock import MagicMock
        h = _loop_host(_bare_handler())
        _watch(h)
        h._process_outbound = MagicMock(side_effect=RuntimeError("body"))
        h.health = MagicMock()
        h.health.record_error.side_effect = RuntimeError("health broke")
        with pytest.raises(RuntimeError):
            asyncio.run(h._async_run())
        assert h.stats.get("meshcore_dm_ack_abandoned_at_stop") == 1

    def test_witnessed_when_the_task_is_cancelled(self, clock):
        import asyncio
        h = _loop_host(_bare_handler())
        _watch(h)

        async def never(_s):
            await asyncio.Event().wait()
        h._async_wait = never

        async def main():
            t = asyncio.ensure_future(h._async_run())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
        # real clock for the event loop: the fixture's frozen monotonic
        # would stall asyncio.sleep (r5 drill note) -- sleep(0) only here
        asyncio.run(main())
        assert h.stats.get("meshcore_dm_ack_abandoned_at_stop") == 1

    def test_counts_every_pending_watch_once_and_clears(self, clock, caplog):
        import asyncio
        h = _loop_host(_bare_handler())
        for c in (1, 2, 3):
            _watch(h, c)
        h._async_wait = _stop_after(h, 3)
        asyncio.run(h._async_run())
        assert h.stats.get("meshcore_dm_ack_abandoned_at_stop") == 3
        assert len(h._dm_acks) == 0                 # cleared: never counted twice
        assert any("3 MeshCore DM watch" in r.getMessage() and "UNKNOWN" in r.getMessage()
                   for r in _warns(caplog))
        clock[0] += 400
        h._sweep_dm_acks()
        assert h._message_queue.empty()             # no later ✗ for an abandoned watch

    def test_a_clean_stop_with_nothing_pending_is_silent(self, caplog):
        import asyncio
        h = _loop_host(_bare_handler())
        h._async_wait = _stop_after(h, 1)
        asyncio.run(h._async_run())
        assert "meshcore_dm_ack_abandoned_at_stop" not in h.stats
        assert not _warns(caplog)

    def test_stop_count_failure_is_witnessed(self, caplog):
        h = _bare_handler()
        h._dm_acks = MagicMock()
        h._dm_acks.abandon = MagicMock(side_effect=RuntimeError("x"))
        h._abandon_dm_acks_at_stop()
        assert h.stats.get("meshcore_dm_ack_stop_error") == 1
        assert _warns(caplog)


class TestR5Wording:
    def test_a_table_overwrite_says_too_many(self, clock):
        h = _bare_handler()
        for c in range(1, 10):
            _watch(h, c)
        (t,) = [h._message_queue.get_nowait().content]
        assert "too many DMs in flight" in t and "same code" not in t

    @pytest.mark.parametrize("reason", ["", "bogus", None])
    def test_an_unknown_overwrite_reason_asserts_no_cause(self, reason):
        from gateway.meshcore_dm_reply import DmAckOutcome
        h = _bare_handler()
        h._report_dm_outcome(DmAckOutcome("overwritten", "00000001",
                                          {"contact": "c", "origin": "o"},
                                          6.0, 1.0, reason))
        (t,) = [h._message_queue.get_nowait().content]
        assert "cannot be confirmed" in t
        assert "too many" not in t and "same code" not in t

    def test_the_window_ceiling_is_five_minutes(self):
        from gateway.meshcore_dm_ack_mixin import MAX_DM_ACK_WINDOW_S
        assert MAX_DM_ACK_WINDOW_S == 300.0

    def test_the_info_witness_carries_ids_only(self, clock, caplog):
        import asyncio
        import logging
        h = _bare_handler()
        h._register_dm_ack_watch(SimpleNamespace(payload={
            "expected_ack": b"\x00\x00\x00\x01", "suggested_timeout": 1000}),
            "x", {"contact": "LongContactName", "origin": "SecretOriginName"})
        with caplog.at_level(logging.INFO):
            asyncio.run(h._on_ack(SimpleNamespace(payload={"code": "00000001"})))
        (line,) = [r.getMessage() for r in caplog.records
                   if "DM outcome" in r.getMessage()]
        assert "SecretOriginName" not in line and "LongContactName" not in line
        assert "contact=LongCont" in line

    @pytest.mark.parametrize("name", ["aéck", "Aȼck", "Jäck"])
    def test_a_name_that_is_ack_in_ascii_is_withheld(self, name):
        from gateway.meshcore_dm_reply import notice_name
        assert notice_name(name) == "(name withheld)"


class TestR5RunningLoopNeverAbandons:
    def test_a_watch_expires_normally_while_the_loop_runs(self, clock):
        import asyncio
        h = _loop_host(_bare_handler())
        _watch(h, 1, t=1000)                      # 3 s window

        async def tick(_s):
            clock[0] += 1.0
            tick.n += 1
            if tick.n >= 6:
                h._stop_event.set()
        tick.n = 0
        h._async_wait = tick
        asyncio.run(h._async_run())
        assert h.stats.get("meshcore_dm_ack_expired") == 1
        assert "meshcore_dm_ack_abandoned_at_stop" not in h.stats
