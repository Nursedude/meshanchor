"""Bridged messages, one entry each — did THIS one arrive? (BIC-2)

MeshAnchor twin of MeshForge's screen. It renders ``traces`` from the local
map's ``/api/gateway/delivery`` (this TUI runs as root and never opens the
DB). The gateway judges (``gateway.bridge_trace.judge``); this only words it.
A state this screen does not know reads "unknown", never as a delivery.
"""
import socket
import textwrap
import time
from typing import Any, List

from utils.delivery_view import (
    DAEMON_UNIT, MAP_BASE, _fetch, _organ_state, _unreadable_leg)

TITLE = "BRIDGED MESSAGES"
_PATH = "/api/gateway/delivery"

#: Test-pinned to gateway.bridge_trace.STATES (hfm #7); operator wording
#: 2026-12-22. "{r}" = the reason.
WORDS = {
    "delivered": "delivered",
    "failed": "FAILED: {r}",
    "queued": "queued",
    "sent_broadcast": "sent, cannot be confirmed (to everyone)",
    "sent_no_proof": "sent, no proof seen",
    "not_sent": "not sent: {r}",
    "unknown": "unknown: {r}",
}

NO_SEND = "unknown: accepted, but no send was recorded"


def _wrap(text: str, indent: str = "") -> List[str]:
    return textwrap.wrap(text, width=74, initial_indent=indent,
                         subsequent_indent=indent + "   ") or [indent]


def _to(leg: dict) -> str:
    net, who = str(leg.get("protocol") or "?"), str(leg.get("recipient") or "")
    if who == "^all":
        return f"{net}, everyone"
    if who == "contact":
        return f"{net}, one contact"
    if not who:
        return net
    return f"{net} {who if who.startswith('!') else who[:8]}"


def leg_line(leg: Any) -> str:
    if not isinstance(leg, dict):
        return "unknown: misshaped record"
    state = leg.get("state")
    reason = str(leg.get("reason") or "").replace("_", " ")
    words = WORDS.get(state) if isinstance(state, str) else None
    if words is None:
        text = f"unknown: state {state!r} is newer than this screen"
    else:
        text = words.format(r=reason or "no reason recorded")
        if reason and "{r}" not in words:
            text += f" ({reason})"
    n, k = leg.get("parts"), leg.get("parts_in_state")
    if isinstance(n, int) and isinstance(k, int) and k < n:
        text += f" — {k} of {n} parts"
    return f"{_to(leg)}: {text}"


def entry_lines(entry: Any) -> List[str]:
    if not isinstance(entry, dict):
        return ["?  misshaped entry (not shown)"]
    ts = entry.get("ts")
    try:
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(ts))
    except (TypeError, ValueError, OverflowError, OSError):
        when = "time unknown"
    when = when if ts is not None else "time unknown"
    origin = str(entry.get("origin") or "")
    origin = origin if origin.startswith("!") else origin[:8]
    out = [f"{when}  from {entry.get('source') or '?'} {origin}".rstrip()]
    legs = entry.get("legs")
    if not isinstance(legs, list) or not legs:
        return out + ["    " + NO_SEND]
    for leg in legs:
        out += _wrap("-> " + leg_line(leg), indent="    ")
    return out


def render_messages(fetcher=None, unit_resolver=None,
                    unit_enabled_fn=None) -> str:
    head = f"{TITLE} — {socket.gethostname()}"

    def say(text: str) -> str:
        return "\n".join([head, ""] + _wrap(text))

    snap, why = _fetch(_PATH, fetcher)
    organ = _organ_state(DAEMON_UNIT, unit_resolver, unit_enabled_fn)
    if snap is None:
        leg = _unreadable_leg(TITLE, MAP_BASE + _PATH, organ, why)
        return say(f"{leg.status.upper()} — {leg.why}")
    if "traces" not in snap:
        return say("UNKNOWN — the map service here is older than per-message "
                   "tracing. That is not the same as no messages.")
    traces = snap["traces"]
    if not isinstance(traces, dict) or not isinstance(traces.get("messages"), list):
        return say("UNKNOWN — the message record could not be read.")
    out = [head, ""]
    if organ != "ok":
        out += _wrap(f"⚠ {DAEMON_UNIT} is not seen running ({organ}): this is "
                     "the record it left, nothing new is added.") + [""]
    errors, hidden = traces.get("write_errors"), traces.get("hidden")
    errors = errors if isinstance(errors, int) else 0
    health = snap.get("health")
    lost = health.get("consecutive_write_errors") if isinstance(health, dict) else 0
    errors = max(errors, lost if isinstance(lost, int) else 0)
    hidden = hidden if isinstance(hidden, int) else 0
    if errors > 0:
        out += _wrap(f"⚠ {errors} record write(s) failed — an entry may be "
                     f"missing or incomplete.") + [""]
    if not traces["messages"] and not traces.get("since"):
        out += _wrap("UNKNOWN — the gateway here has not said that it traces "
                     "messages (older than this screen, or never started). "
                     "That is not the same as no messages.")
    elif not traces["messages"]:
        out += (_wrap("UNKNOWN — messages were bridged, or records lost, but "
                      "none can be shown whole.") if errors > 0 or hidden > 0
                else ["No message has been bridged since tracing began."])
    for entry in traces["messages"]:   # newest first
        out += entry_lines(entry)
    if hidden > 0:
        out += [""] + _wrap(f"{hidden} older message(s) not shown.")
    out += [""] + _wrap("delivered = that receiver's own proof came back. "
                        "Nobody acknowledges a channel message.")
    out += _wrap("Not traced here: copies to LXMF broadcast subscribers, and "
                 "what the re-emit bridge puts on MeshCore.")
    return "\n".join(out)
