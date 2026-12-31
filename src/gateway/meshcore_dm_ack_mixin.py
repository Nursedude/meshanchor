"""Directed-DM ack feedback — handler-side mixin (prototype 2026-08-28).

The MeshCoreHandler half of the syn/ack loop described in
``meshcore_dm_reply.py``: register a sent DM's ``expected_ack`` so the ACK
event can be correlated, and feed the outcome back to the originating mesh
as a ``[MC:reply]`` bridge notice. Split out of ``meshcore_handler.py`` per
the 1,500-line cap (MF025) — same pattern as ``MeshCoreRadioOpsMixin``.

Expects on the host class:
- self._dm_acks: PendingDmAcks
- self._message_queue / self._message_callback (MeshCore→bridge fan-out)
- self.stats / self._stats_lock
"""

import logging
import unicodedata
import gateway.bridge_trace as bridge_trace
from queue import Full
from typing import Any, Dict, Optional

from ._meshcore_ingress import warn_ingress_full
from .canonical_message import CanonicalMessage, Protocol
from .meshcore_contact_match import contact_fields, ID_HEX
from .meshcore_contact_notice import contact_label
from .meshcore_dm_reply import (MIN_DM_ACK_WINDOW_S, ack_code_hex,
                                notice_name, notice_reason)

logger = logging.getLogger(__name__)

# Ceiling on one DM's ack window (Fable r4): an absurd suggested_timeout
# (1e308 ms) would make a watch that can never close. 5 min is far past any
# LoRa round trip the radio's own estimate produces; a later ACK still
# lands as "late" from the ring.
MAX_DM_ACK_WINDOW_S = 300.0

# Where a reply context carries its on-disk row id (BIC-2 MA 1b). Set ONCE
# at acceptance (send_text); every later path reads it to CLOSE that row —
# one constant for the writer and every reader, hfm #5.
DM_ROW_KEY = "_dm_row"
#: (name, pk8) of the contact the query resolved to (1c Q7/Q11). Internal
#: like DM_ROW_KEY: every "_dm_" key stays out of the notice's metadata.
DM_RESOLVED_KEY = "_dm_resolved"
_INTERNAL_PREFIX = "_dm_"

# PendingDmAcks outcome kind → the store's outcome word. A kind missing
# here is caught + witnessed by _store_dm_outcome (the notice still goes
# out); pinned equal to _DM_OUTCOME_STAT's keys by test (hfm #7).
_DM_STORE_OUTCOME = {
    "delivered": "delivered",
    "late": "late",
    "no_ack_seen": "no_receipt",
    "overwritten": "cannot_confirm",
}


def _ctx_names(reply_ctx: Any) -> tuple:
    """(contact, origin) for the store; a malformed ctx — or a value whose
    str() raises (1b r7 nit 1) — reads "?", which the row then SHOWS."""
    if not isinstance(reply_ctx, dict):
        return ("?", "?")

    def _s(key: str) -> str:
        try:
            return str(reply_ctx.get(key, "?"))
        except Exception:
            return "?"
    return (_s("contact"), _s("origin"))


def _ctx_resolved(reply_ctx: Any) -> Dict[str, str]:
    """Store kwargs for the resolution the ctx carries; {} when none."""
    r = reply_ctx.get(DM_RESOLVED_KEY) if isinstance(reply_ctx, dict) else None
    if isinstance(r, tuple) and len(r) == 2:
        return {"resolved_name": str(r[0]), "resolved_pk": str(r[1])}
    return {}


def _ctx_who(reply_ctx: Any, query: Any, *, quoted: bool = False) -> str:
    """Who a notice names (1c Q11): the RESOLVED contact as "Name" (8hex)
    when the ctx carries one, else the query as before."""
    r = _ctx_resolved(reply_ctx)
    if r:
        return contact_label(r["resolved_name"], r["resolved_pk"])
    name = notice_name(query)
    return f"'{name}'" if quoted else name


def _dm_row_of(reply_ctx: Any) -> Optional[int]:
    row = reply_ctx.get(DM_ROW_KEY) if isinstance(reply_ctx, dict) else None
    return row if isinstance(row, int) and not isinstance(row, bool) else None


class MeshCoreDmAckMixin:
    """Ack-watch registration + [MC:reply] notice emission for directed DMs."""

    def _register_dm_ack_watch(self, send_evt: Any, destination: str,
                               reply_ctx: Dict[str, Any]) -> None:
        """Register a sent DM's expected_ack for ACK correlation.

        A send result without a usable expected_ack (simulator, API drift)
        is witnessed by a stat and NOT watched — no ack notice will ever be
        emitted for it, which is honest: we cannot claim a delivery we
        cannot correlate. Never raises (the DM itself already succeeded).

        The reply's row (opened at acceptance) is marked aired with the
        window the watch REALLY uses, then closed by the outcome; closed
        "unwatchable" here when there is no code or registration fails.
        """
        settled = False          # the row is closed, or the watch owns it
        watch_ctx = reply_ctx     # a non-mapping is register()'s to refuse
        try:
            payload = getattr(send_evt, 'payload', None)
            exp = payload.get('expected_ack') if isinstance(payload, dict) else None
            code = ack_code_hex(exp)
            if not code:
                settled = True
                self._store_dm_final(reply_ctx, "unwatchable",
                                     "no expected_ack in the send result")
                with self._stats_lock:
                    self.stats.setdefault('meshcore_dm_ack_unwatchable', 0)
                    self.stats['meshcore_dm_ack_unwatchable'] += 1
                logger.debug(
                    f"DM to {destination!r} sent but expected_ack absent — "
                    f"delivery will be unconfirmed")
                # the radio still sent it: it still took an ack slot
                self._note_unwatched_dm_send()
                return
            timeout_ms = 5000
            if isinstance(payload, dict):
                try:
                    timeout_ms = int(payload.get('suggested_timeout') or 5000)
                except (TypeError, ValueError, OverflowError):
                    pass     # inf/nan/junk: fall back, still watched
            # 3x the radio's suggestion — BELIEVED, not measured (12-11: no
            # directed DM in 26 days of meshanchor-server's journal). Nothing
            # retries: this bridge sends once and the companion firmware's
            # onSendTimeout is empty. suggested_timeout is a COMPUTED airtime
            # estimate, so the margin covers estimate error on multi-hop
            # paths. A too-long window only delays a "no receipt" notice; a
            # too-short one would write off a delivered DM. The late ring
            # (PendingDmAcks.match → "late") is the instrument that sizes it.
            try:
                window_s = min((timeout_ms / 1000.0) * 3, MAX_DM_ACK_WINDOW_S)
            except OverflowError:                   # an int past float range
                window_s = MAX_DM_ACK_WINDOW_S
            # the row stores the window the watch REALLY uses (r2 N3)
            window_s = max(MIN_DM_ACK_WINDOW_S, window_s)
            row = _dm_row_of(reply_ctx)
            if row is not None:
                self._dm_store_call("aired", row, window_s=window_s)
            elif isinstance(reply_ctx, dict):
                # no row from acceptance (store was down then): open one now
                row = self._dm_store_call("open", *_ctx_names(reply_ctx),
                                          window_s=window_s,
                                          **_ctx_resolved(reply_ctx))
                if row is not None:
                    watch_ctx = {**reply_ctx, DM_ROW_KEY: row}
            overwritten = self._dm_acks.register(code, watch_ctx,
                                                 timeout_s=window_s)
            settled = True
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_ack_watch', 0)
                self.stats['meshcore_dm_ack_watch'] += 1
            self._report_dm_outcomes(overwritten)
        except Exception as e:
            # register() validates before mutating, so nothing it held is
            # lost — but THIS send is unwatched: witness it and still count
            # its radio slot (Fable r2)
            self._dm_witness_error('meshcore_dm_ack_watch_error',
                                   f"DM ack-watch registration failed: {e}")
            if not settled:      # never left to read "unknown"
                self._store_dm_final(watch_ctx, "unwatchable",
                                     "watch registration failed")
            self._note_unwatched_dm_send()

    # ── BIC-2 MA 1b: the on-disk row per bridged reply ──

    def _accept_dm_reply(self, reply_ctx: Any) -> Any:
        """Open the reply's row at acceptance; return the context carrying
        its id (the ONE seam, review r2). Never raises; a store that cannot
        open it is witnessed and the context goes on without an id."""
        if not isinstance(reply_ctx, dict) or _dm_row_of(reply_ctx) is not None:
            return reply_ctx
        row = self._dm_store_call("accept", *_ctx_names(reply_ctx))
        return {**reply_ctx, DM_ROW_KEY: row} if row is not None else reply_ctx

    def _note_dm_resolved(self, reply_ctx: Any, contact: Any) -> Any:
        """The reply's query resolved to ``contact`` (1c Q7): record it on
        the row and return the ctx carrying it, so every later notice names
        whom the DM really went to. Never raises; a plain DM (ctx None)
        is returned unchanged."""
        if not isinstance(reply_ctx, dict):
            return reply_ctx
        try:
            name, pk = contact_fields(contact)
            resolved = (name, pk[:ID_HEX])
        except Exception as e:
            self._dm_witness_error('meshcore_dm_store_error',
                                   f"DM resolution not recorded: "
                                   f"{type(e).__name__}")
            return reply_ctx
        row = _dm_row_of(reply_ctx)
        if row is not None:
            self._dm_store_call("resolved", row, *resolved)
        return {**reply_ctx, DM_RESOLVED_KEY: resolved}

    def _dm_store_call(self, method: str, *args: Any, **kw: Any) -> Any:
        """Call the reply store; never raises. A missing store and a failing
        store each leave their own counter (hfm #9). Returns None on
        either."""
        store = getattr(self, "_dm_store", None)
        if store is None:
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_store_unavailable', 0)
                self.stats['meshcore_dm_store_unavailable'] += 1
            return None
        try:
            return getattr(store, method)(*args, **kw)
        except Exception as e:
            self._dm_witness_error('meshcore_dm_store_error',
                                   f"DM delivery store {method} failed: "
                                   f"{type(e).__name__}: {e}")
            return None

    def _store_dm_final(self, reply_ctx: Any, outcome: str,
                        reason: str = "") -> Optional[int]:
        """Close the reply's row with an outcome known now; with no row id
        (store down at acceptance) record one. Never raises; a context of
        None (a plain DM, not a bridged reply) writes nothing. Returns the
        row's id, None when there is no row."""
        if reply_ctx is None:
            return None
        row = _dm_row_of(reply_ctx)
        if row is not None:
            self._dm_store_call("close", row, outcome, reason=reason)
            return row
        return self._dm_store_call("record", *_ctx_names(reply_ctx), outcome,
                                   reason=reason, **_ctx_resolved(reply_ctx))

    def record_dm_refusal(self, reply_ctx: Any, outcome: str,
                          reason: str) -> Optional[int]:
        """A reply the BRIDGE refused before any TX (1d Q7: unverified
        sender): one closed row, no notice from here. Returns the row's id
        for a caller that sends one. Never raises."""
        return self._store_dm_final(reply_ctx, outcome, reason)

    def note_dm_notice(self, row: Any, state: str, reason: str = "") -> None:
        """The notice leg's state onto the reply's row (1d Q5/Q6). A notice
        with no row (store down at acceptance) is witnessed, not written.
        Never raises."""
        if not isinstance(row, int) or isinstance(row, bool):
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_notice_unrecorded', 0)
                self.stats['meshcore_dm_notice_unrecorded'] += 1
            return
        self._dm_store_call("notice", row, state, reason=reason)

    def _store_dm_outcome(self, o: Any) -> None:
        """Close the watched reply's row with its outcome. Never raises:
        it runs BEFORE the mesh notice, which a store fault must not cost."""
        try:
            row = _dm_row_of(o.ctx)
            outcome = _DM_STORE_OUTCOME[o.kind]
            reason = str(getattr(o, "reason", "") or "")
            elapsed = round(float(o.elapsed_s), 3)
        except Exception as e:
            self._dm_witness_error('meshcore_dm_store_error',
                                   f"DM delivery store close skipped: {e}")
            return
        if row is None:
            # the store was down at accept AND air (r5 #4): record the
            # outcome now rather than leave zero rows — and put the id back
            # into the watch's ctx, which the late ring shares, so a late
            # ACK overwrites THIS row instead of adding a second (r6 I1)
            rid = self._dm_store_call("record", *_ctx_names(o.ctx), outcome,
                                      reason=reason, elapsed_s=elapsed,
                                      **_ctx_resolved(o.ctx))
            if isinstance(rid, int) and isinstance(o.ctx, dict):
                o.ctx[DM_ROW_KEY] = rid
            return
        self._dm_store_call("close", row, outcome, elapsed_s=elapsed,
                            reason=reason)

    def _note_unwatched_dm_send(self) -> None:
        """A DM without reply_ctx went out — it still takes one of the
        companion's ack slots (review r1 I1). Never raises."""
        try:
            outs = self._dm_acks.note_send()
        except Exception as e:
            self._dm_witness_error('meshcore_dm_ack_count_error',
                                   f"DM send count failed: {e}")
            return
        self._report_dm_outcomes(outs)

    def _sweep_dm_acks(self) -> None:
        """Close every watch whose window has passed (run-loop tick).

        Never raises: a sweep error must not take the radio loop down."""
        try:
            outs = self._dm_acks.expire()
        except Exception as e:
            self._dm_witness_error('meshcore_dm_ack_sweep_error',
                                   f"DM ack sweep failed: {e}")
            return
        self._report_dm_outcomes(outs)

    def _report_dm_outcomes(self, outs: Any) -> None:
        """Report each outcome on its own: one that raises must not drop
        the rest — they were already removed from the registry (Fable r2)."""
        for o in outs:
            try:
                self._report_dm_outcome(o)
            except Exception as e:
                self._dm_witness_error(
                    'meshcore_dm_outcome_report_error',
                    f"DM outcome {getattr(o, 'kind', '?')} for code="
                    f"{str(getattr(o, 'code', ''))[:8]} not reported: {e}")

    def _dm_witness_error(self, stat: str, msg: str) -> None:
        """A swallow with a witness: a counter a probe can read + WARNING
        (honest_failure_modes #9)."""
        with self._stats_lock:
            self.stats.setdefault(stat, 0)
            self.stats[stat] += 1
        logger.warning(msg)

    # stat + notice per outcome kind. Notice wording NEVER contains "ack"
    # (auto-responder bounce, see _emit_dm_notice) and never "failed": a
    # missing receipt is UNKNOWN, not loss.
    _DM_OUTCOME_STAT = {
        "delivered": "meshcore_dm_ack_confirmed",
        "late": "meshcore_dm_ack_late",
        "no_ack_seen": "meshcore_dm_ack_expired",
        "overwritten": "meshcore_dm_ack_overwritten",
    }

    def _report_dm_outcome(self, o: Any) -> None:
        stat = self._DM_OUTCOME_STAT[o.kind]
        with self._stats_lock:
            self.stats.setdefault(stat, 0)
            self.stats[stat] += 1
        self._store_dm_outcome(o)
        event = o.ctx.get("_dm_trace_event")
        if event and o.kind in ("delivered", "late"):
            with bridge_trace.resume(
                    {bridge_trace.TRACE_KEY: o.ctx.get("_dm_trace")}):
                bridge_trace.mark("delivered", "meshcore", bridge_trace.CONTACT,
                                  event_id=event)
        # witness line: ids + timings only — reply_ctx carries no text
        logger.info(
            f"MeshCore DM outcome {o.kind}: code={o.code[:8]} "
            f"contact={str(o.ctx.get('contact', '?'))[:8]} "
            f"elapsed={o.elapsed_s:.1f}s window={o.window_s:.0f}s")
        # names that contain "ack" are withheld from the mesh (operator 12-11)
        contact = _ctx_who(o.ctx, o.ctx.get('contact', '?'))
        origin = notice_name(o.ctx.get('origin', '?'))
        if o.kind == "delivered":
            text = f"✓ {contact} received the reply from {origin}"
        elif o.kind == "late":
            text = (f"✓ {contact} received the reply from {origin} "
                    f"(late, after {o.elapsed_s:.0f}s)")
        elif o.kind == "no_ack_seen":
            text = (f"✗ {contact}: no receipt from their radio within "
                    f"{o.window_s:.0f}s for the reply from {origin} — "
                    f"it may still have arrived")
        elif getattr(o, "reason", "") == "same_code":
            text = (f"? {contact}: the reply from {origin} cannot be "
                    f"confirmed — a second DM went out with the same code")
        elif getattr(o, "reason", "") == "table":
            text = (f"? {contact}: the reply from {origin} cannot be "
                    f"confirmed — too many DMs in flight on this radio")
        else:
            # a cause we did not measure is never named (Fable r5)
            text = (f"? {contact}: the reply from {origin} cannot be "
                    f"confirmed")
        self._emit_dm_notice(text, o.ctx)

    def _notice_dm_refused(self, destination: str, err: Any,
                           reply_ctx: Optional[Dict[str, Any]], *,
                           device: bool = False,
                           word: Optional[str] = None) -> None:
        """A companion ERROR for a DM that carries a reply_ctx must not
        vanish silently from the originating mesh (review C, 2026-09-23).

        ``device`` = the caller saw a device ERR frame
        (``companion_device_refusal``): only then "refused … not
        delivered". Without that evidence the send may have keyed: the row
        reads send_error and the notice says unknown (MA 1b r3/r4). Never
        raises."""
        if reply_ctx is None:
            return
        try:
            if device:
                self._store_dm_final(reply_ctx, "refused",
                                     word or "companion error")
                # the TOKEN, never the free-text err (r6 P1)
                text = (f"✗ MeshCore companion refused the DM to "
                        f"{_ctx_who(reply_ctx, destination, quoted=True)} "
                        f"(companion said: "
                        f"{notice_reason(word or 'companion error')}) — "
                        f"reply not delivered")
            else:
                self._store_dm_final(reply_ctx, "send_error",
                                     word or "companion error")
                text = (f"? MeshCore companion did not confirm the DM to "
                        f"{_ctx_who(reply_ctx, destination, quoted=True)} "
                        f"— unknown whether "
                        f"the reply went out")
            self._emit_dm_notice(text, reply_ctx)
        except Exception as e:
            self._dm_witness_error("meshcore_dm_notice_error",
                                   f"DM refusal notice failed: "
                                   f"{type(e).__name__}")

    def _correlate_dm_ack(self, payload: Any) -> None:
        """Match an ACK event against watched DMs; emit the ✓ notice on a hit.

        A watch whose window closed is still matched from the late ring
        ("late"). Unmatched ACKs (other traffic, or a watch older than the
        late ring) are counted in meshcore_acks and otherwise ignored —
        absence of a watch is not an error.
        """
        code = ""
        if isinstance(payload, dict):
            code = ack_code_hex(payload.get('code'))
        try:
            outcome = self._dm_acks.match(code) if code else None
        except Exception as e:
            # the ACK entry is a swallow site too (Fable r4): never leave it
            # to _on_ack's generic DEBUG guard
            self._dm_witness_error('meshcore_dm_ack_match_error',
                                   f"DM ack match failed: {e}")
            return
        if outcome is not None:
            self._report_dm_outcomes([outcome])   # the ONE guarded reporter

    def _abandon_dm_acks_at_stop(self) -> None:
        """The run loop is exiting: watches still pending can get no outcome
        on the mesh (the bridge is going down). Witness them — count +
        WARNING — so a stop is never a silent age-out (Fable r4)."""
        try:
            n = self._dm_acks.abandon()
        except Exception as e:
            self._dm_witness_error('meshcore_dm_ack_stop_error',
                                   f"DM ack stop count failed: {e}")
            return
        if n:
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_ack_abandoned_at_stop', 0)
                self.stats['meshcore_dm_ack_abandoned_at_stop'] += n
            logger.warning(f"{n} MeshCore DM watch(es) abandoned at stop — "
                           f"their outcome is UNKNOWN")

    def _emit_dm_notice(self, text: str, reply_ctx: Dict[str, Any], *,
                        refusal: bool = False) -> None:
        """Feed a directed-DM outcome back to the originating mesh.

        ``refusal`` = nothing was handed to the radio (a wrong name): the
        router counts it with his other refusals, three an hour. What became
        of a DM that was tried is always told.

        Injected into the MeshCore→bridge queue with source_address 'reply'.
        Since 1d the bridge does NOT fan it out: _process_meshcore_to_bridge
        hands any message carrying ``dm_reply_notice`` to the notice router
        (``dm_notice_router``), which sends '[MC:reply] …' as a direct LXMF
        to the requester ONLY, or records it held / undeliverable on the
        row (``dm_notice_row``). The '[MC:' marker still doubles as the
        split-horizon guard. A full queue leaves a stat witness — the notice
        is best-effort, the DM itself already stands.

        The label must NOT contain 'ack': mesh-side auto-responders trigger
        on it, and the notice then feeds the responder it reports on —
        observed 2026-08-29 as a notice→bot-ack→notice bounce ('[MC:ack] ✗…'
        answered by '@moc3 ✋Ack to you!' 5s later, producing a second ✗).
        """
        if "ack" in unicodedata.normalize("NFKC", text).casefold():
            # backstop for any call site that skipped notice_name(): refuse
            # LOUDLY rather than feed the auto-responder (operator 12-11)
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_notice_withheld_ack', 0)
                self.stats['meshcore_dm_notice_withheld_ack'] += 1
            logger.warning(
                "DM notice withheld: its text contains 'ack' "
                "(a name or reason skipped notice_name/notice_reason)")
            return
        try:
            notice = CanonicalMessage(
                content=text,
                source_address="reply",
                source_network=Protocol.MESHCORE.value,
                is_broadcast=False,
            )
            notice.metadata['dm_reply_notice'] = {
                k: v for k, v in dict(reply_ctx).items()
                if not str(k).startswith(_INTERNAL_PREFIX)}
            # 1d: the bridge's notice router records the notice leg on THIS
            # row — carried beside the ctx, never inside it
            notice.metadata['dm_notice_row'] = _dm_row_of(reply_ctx)
            if refusal:
                notice.metadata['dm_refusal'] = True
            if self._message_queue is not None:
                self._message_queue.put_nowait(notice)
            if self._message_callback:
                try:
                    self._message_callback(notice)
                except Exception as e:
                    self._dm_witness_error(
                        "meshcore_dm_notice_callback_error",
                        f"DM notice callback error: {e}")
        except Full:
            with self._stats_lock:
                self.stats.setdefault('meshcore_dm_notice_dropped_full', 0)
                self.stats['meshcore_dm_notice_dropped_full'] += 1
            # a notice, not an operator's message: own counter, shared voice
            warn_ingress_full(self, "DM notice dropped")
        except Exception as e:
            self._dm_witness_error("meshcore_dm_notice_error",
                                   f"DM notice emit failed: {e}")
