"""CS-1 outward feed: our observer's packets to ONE community CoreScope.

Operator, 2026-12-26: it must never cut us off from our own fleet. So:

- the radio loop only appends to a small bounded queue (``offer``). ONE worker
  thread does everything else: DNS, connect, TLS, send, wait;
- it speaks just enough MQTT 3.1.1 to publish, on its own socket. Not paho:
  paho keeps every inbound QoS 2 message without a limit, and one malformed
  packet ends its thread for good (Fable r1, both reproduced). Here the only
  things read are CONNACK, PUBACK and PINGRESP, each a few bytes; anything
  else from the far server closes the link. Nothing can come in;
- every failure stays here: a state and a counter, never an exception in the
  radio loop. No failure ends the worker;
- TLS on and failing means not connected. It never falls back to plain.

QoS 1, one packet in flight: ``acked`` = the server said it has the packet.
That is not proof that CoreScope stored it, and the status line says so.
"""

from __future__ import annotations

import json
import logging
import os
import re
import select
import socket
import ssl
import struct
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .meshcore_observer import is_valid_iata, observer_enabled

logger = logging.getLogger(__name__)

_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?")
QUEUE_MAX = 100
MAX_AGE_S = 30.0          # older than this it would read as a slow clock over there
IO_TIMEOUT_S = 10.0       # connect, handshake step, send, and each answer
PING_EVERY_S = 30.0       # half the keepalive we announce
KEEPALIVE_S = 60
RETRY_S = (5.0, 300.0)    # doubles from the first to the second
_STEADY_S = 60.0          # a link that lasted this long earns a quick retry

# state -> (tone, what the operator reads). Closed enum, closed consumer.
FEED_STATES: Dict[str, Tuple[str, str]] = {
    "disabled": ("off", "OFF"),
    "not_started": ("unknown", "on, waiting for the radio to connect first"),
    "observer_off": ("bad", "on, but the observer is off: nothing to send"),
    "config_error": ("bad", "not started: config error"),
    "no_login": ("bad", "not started: no login saved"),
    "client_error": ("bad", "not started: login or settings unusable"),
    "connecting": ("unknown", "not connected: first try still running"),
    "unreachable": ("bad", "not connected, retrying"),
    "login_refused": ("bad", "not connected: the server refused our login"),
    "down": ("bad", "connection lost, retrying"),
    "worker_dead": ("bad", "stopped by an internal error: restart the daemon"),
    "never": ("unknown", "connected, no packet acknowledged yet on this connection"),
    "ok": ("ok", "ok"),
}


def login_path() -> Path:
    from utils.paths import get_real_user_home
    return get_real_user_home() / ".config" / "meshanchor" / "meshcore_feed_login.json"


def save_login(username: str, password: str, path: Optional[Path] = None) -> None:
    """Write the login 0600, owned by the operator (the daemon's user)."""
    from utils.paths import atomic_write_text, chown_to_operator
    path = path or login_path()
    atomic_write_text(path, json.dumps({"username": username, "password": password}))
    os.chmod(path, 0o600)
    chown_to_operator(path)


def read_login(path: Optional[Path] = None) -> Tuple[Optional[Dict[str, str]], str]:
    """(login, "") or (None, why). ``why`` never quotes the file."""
    path = path or login_path()
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return None, "no login saved"
    except (OSError, ValueError) as e:
        return None, f"login file unreadable ({type(e).__name__})"
    user = doc.get("username") if isinstance(doc, dict) else None
    pw = doc.get("password") if isinstance(doc, dict) else None
    if not isinstance(user, str) or not user or not isinstance(pw, str):
        return None, "login file has no username and password"
    return {"username": user, "password": pw}, ""


def target_error(host: Any, port: Any) -> Optional[str]:
    """Why this server cannot be meant, or None. The TUI asks the same rule."""
    bad = "feed_host is not a plain host name (no mqtt://, no port, no spaces)"
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        return bad
    try:
        host.encode("idna")                # what the resolver will do with it
    except UnicodeError:
        return bad
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return "feed_port is not a port number"
    return None


def open_feed(cfg: Any, login: Optional[Dict[str, str]] = None,
              **kw: Any) -> Tuple[Optional["CommunityFeed"], Dict[str, Any]]:
    """(running feed, {}) or (None, {"state", "reason"}). Never raises."""
    errors = getattr(cfg, "_config_errors", None) or {}
    for flag in ("feed_enabled", "feed_tls"):
        if flag in errors:
            return None, {"state": "config_error", "reason": errors[flag]}
    if getattr(cfg, "feed_enabled", False) is not True:
        return None, {"state": "disabled"}
    if not observer_enabled(cfg):
        return None, {"state": "observer_off"}
    if not is_valid_iata(getattr(cfg, "observer_iata", "")):
        return None, {"state": "config_error", "reason": "observer_iata is not a 3-letter code"}
    host, port = getattr(cfg, "feed_host", ""), getattr(cfg, "feed_port", 0)
    why = target_error(host, port)
    if why:
        return None, {"state": "config_error", "reason": why}
    if login is None:
        login, why = read_login()
        if login is None:
            return None, {"state": "no_login", "reason": why}
    try:
        feed = CommunityFeed(host, port, login, tls=getattr(cfg, "feed_tls", None) is not False, **kw)
        return feed.start(), {}
    except Exception as e:
        logger.warning("MeshCore feed could not start: %s", type(e).__name__)
        return None, {"state": "client_error", "reason": type(e).__name__}


# ── the MQTT 3.1.1 we speak ───────────────────────────────────────────────

_CONNACK, _PUBACK, _PINGRESP = 0x20, 0x40, 0xD0
_ANSWER_SIZE = {_CONNACK: 2, _PUBACK: 2, _PINGRESP: 0}
_PINGREQ, _DISCONNECT = b"\xc0\x00", b"\xe0\x00"


class LinkError(Exception):
    """The link is unusable; the text is safe to show."""


class LoginRefused(LinkError):
    pass


def _text(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


def _packet(kind: int, body: bytes) -> bytes:
    n, size = len(body), bytearray()
    while True:
        n, low = n >> 7, n & 127
        size.append(low | (128 if n else 0))
        if not n:
            return bytes([kind]) + bytes(size) + body


class CommunityFeed:
    def __init__(self, host: str, port: int, login: Dict[str, str], *, tls: bool,
                 queue_max: int = QUEUE_MAX, max_age_s: float = MAX_AGE_S,
                 io_timeout_s: float = IO_TIMEOUT_S, ping_every_s: float = PING_EVERY_S,
                 retry_s: Tuple[float, float] = RETRY_S, clock: Any = time.monotonic):
        self._host, self._port, self._tls = host, port, tls
        self._hello = _packet(0x10, _text("MQTT") + bytes([4, 0xC2])
                              + struct.pack(">H", KEEPALIVE_S)
                              + _text("mafeed" + os.urandom(6).hex())
                              + _text(login["username"]) + _text(login["password"]))
        self._queue_max, self._max_age = queue_max, max_age_s
        self._io_timeout, self._ping_every, self._retry = io_timeout_s, ping_every_s, retry_s
        self._clock = clock
        self._cond = threading.Condition()
        self._queue: deque = deque()
        self._sock: Optional[socket.socket] = None
        self._state, self._reason, self._stop = "connecting", "", False
        self._last_error = ""              # kept across a reconnect
        self._acked = self._disconnects = self._mid = 0
        self._last_acked: Optional[float] = None
        self._dropped = {"queue_full": 0, "expired": 0, "unacknowledged": 0}
        self._worker = threading.Thread(target=self._run, name="meshcore-feed", daemon=True)

    def start(self) -> "CommunityFeed":
        self._worker.start()
        return self

    def stop(self) -> None:
        """Signal and return. A worker inside a connect ends at its timeout."""
        with self._cond:
            self._stop = True
            sock = self._sock
            self._cond.notify_all()
        if sock is not None:
            try:
                # Wakes a blocked read, send or handshake. The BASE shutdown:
                # SSLSocket's own drops the TLS layer first, and a send racing
                # it would leave in clear (Fable r2, reproduced).
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

    # ── the radio loop's side: append and return ──────────────────────────

    def offer(self, topic: str, body: Dict[str, Any]) -> None:
        with self._cond:
            self._expire()
            if len(self._queue) >= self._queue_max:
                self._queue.popleft()
                self._dropped["queue_full"] += 1
            self._queue.append((self._clock(), topic, body))
            self._cond.notify_all()

    def _expire(self) -> None:
        cutoff = self._clock() - self._max_age
        while self._queue and self._queue[0][0] < cutoff:
            self._queue.popleft()
            self._dropped["expired"] += 1

    # ── the worker ────────────────────────────────────────────────────────

    def _set(self, state: str, reason: str = "") -> None:
        with self._cond:
            changed = state != self._state
            self._state, self._reason = state, reason
            self._last_error = reason or self._last_error
        if changed:                        # one line per change, not per retry
            log = logger.info if state in ("never", "ok") else logger.warning
            log("MeshCore feed to %s:%s: %s%s", self._host, self._port,
                FEED_STATES[state][1], f" ({reason})" if reason else "")

    def _run(self) -> None:
        delay = self._retry[0]
        while not self._stop:
            began, linked = self._clock(), False
            try:
                self._open()
                linked = True
                self._set("never")
                self._serve()
            except LoginRefused as e:
                state, why = "login_refused", str(e)
            except Exception as e:         # nothing may end this thread
                state = "down" if linked else "unreachable"
                why = str(e) if isinstance(e, LinkError) else type(e).__name__
            else:
                state, why = "down", "stopped"
            self._close(linked)
            if self._stop:
                return
            self._disconnects += linked
            self._set(state, why)
            if linked and self._clock() - began > _STEADY_S:
                delay = self._retry[0]
            with self._cond:
                self._cond.wait_for(lambda: self._stop, timeout=delay)
            delay = min(delay * 2, self._retry[1])

    def _open(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._io_timeout)
        with self._cond:
            self._sock = sock              # from here stop() can wake us
            if self._stop:
                raise LinkError("stopped")
        if self._tls:                      # system CAs, name checked, no fallback
            tls = ssl.create_default_context().wrap_socket(
                sock, server_hostname=self._host, do_handshake_on_connect=False)
            with self._cond:
                self._sock = tls           # before the handshake, so stop() reaches it
                if self._stop:
                    raise LinkError("stopped")
            tls.do_handshake()
        self._sock.sendall(self._hello)
        code = self._answer(_CONNACK)[1]
        if code in (4, 5):
            raise LoginRefused(f"code {code}")
        if code:
            raise LinkError(f"server refused the connection, code {code}")

    def _close(self, linked: bool) -> None:
        with self._cond:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.settimeout(0.5)
                if linked:
                    sock.sendall(_DISCONNECT)
            except (OSError, ValueError):
                pass
            sock.close()

    def _answer(self, want: int) -> bytes:
        """The ONE packet we are waiting for, or the link is dropped. Reads at
        most 4 bytes, whatever the server sends, inside one deadline."""
        deadline, got, need = self._clock() + self._io_timeout, b"", 2
        while len(got) < need:
            left = deadline - self._clock()
            if left <= 0:
                raise LinkError("the server stopped answering")
            self._sock.settimeout(left)
            try:
                part = self._sock.recv(need - len(got))
            except TimeoutError:
                raise LinkError("the server stopped answering") from None
            if not part:
                raise LinkError("the server closed the connection")
            got += part
            if len(got) == 2:
                if got[0] != want or got[1] != _ANSWER_SIZE[want]:
                    raise LinkError("the server sent something we do not accept")
                need = 2 + got[1]
        return got[2:]

    def _serve(self) -> None:
        last_io = self._clock()
        while True:
            with self._cond:
                self._expire()
                if not self._queue and not self._stop:
                    self._cond.wait(1.0)
                    self._expire()
                if self._stop:
                    return
                item = self._queue.popleft() if self._queue else None
            if item is not None:
                self._publish(item[1], item[2])
                last_io = self._clock()
            elif self._readable():         # we asked for nothing
                raise LinkError(self._unasked())
            elif self._clock() - last_io >= self._ping_every:
                self._write(_PINGREQ)
                self._answer(_PINGRESP)
                last_io = self._clock()

    def _readable(self) -> bool:
        pending = getattr(self._sock, "pending", None)
        if pending is not None and pending():
            return True
        ready = select.poll()              # not select(): fds above 1023 are fine
        ready.register(self._sock, select.POLLIN)
        if not ready.poll(0):
            return False
        if pending is None:
            return True
        # TLS: session tickets are records without data, not a message.
        self._sock.settimeout(0)
        try:
            self._idle_byte = self._sock.recv(1)
            return True
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return False

    _idle_byte: Optional[bytes] = None

    def _unasked(self) -> str:
        byte, self._idle_byte = self._idle_byte, None
        if byte is None:
            byte = self._sock.recv(1)
        return ("the server sent something we do not accept" if byte
                else "the server closed the connection")

    def _write(self, data: bytes) -> None:
        self._sock.settimeout(self._io_timeout)
        try:
            self._sock.sendall(data)
        except TimeoutError:
            raise LinkError("the server stopped taking packets") from None

    def _publish(self, topic: str, body: Dict[str, Any]) -> None:
        self._mid = self._mid % 65535 + 1
        mid = struct.pack(">H", self._mid)
        try:
            self._write(_packet(0x32, _text(topic) + mid + json.dumps(body).encode("utf-8")))
            if self._answer(_PUBACK) != mid:
                raise LinkError("the server acknowledged the wrong packet")
        except BaseException:
            with self._cond:
                self._dropped["unacknowledged"] += 1
            raise
        with self._cond:
            self._acked += 1
            self._last_acked = self._clock()
        self._set("ok")

    def snapshot(self) -> Dict[str, Any]:
        with self._cond:
            self._expire()
            dead = not self._worker.is_alive() and not self._stop
            out = {"state": "worker_dead" if dead else self._state,
                   "server": f"{self._host}:{self._port}", "tls": self._tls,
                   "acked": self._acked, "waiting": len(self._queue),
                   "dropped": dict(self._dropped), "disconnects": self._disconnects,
                   "last_acked_age_s": (None if self._last_acked is None
                                        else self._clock() - self._last_acked)}
            if self._reason:
                out["reason"] = self._reason
            if self._last_error:
                out["last_error"] = self._last_error
            return out


def feed_line(view: Any) -> Tuple[str, str]:
    """(tone, line) from one ``read_observer`` view. A daemon that is stale,
    stopped or older than this code is UNKNOWN, never what it last said."""
    context = getattr(view, "context", None) or {}
    raw = getattr(view, "raw", None)
    if raw is None or context.get("faults"):
        return "unknown", "UNKNOWN: the daemon's status is not current"
    feed = raw.get("feed") if isinstance(raw, dict) else None
    state = feed.get("state") if isinstance(feed, dict) else None
    if not isinstance(state, str) or state not in FEED_STATES:
        return "unknown", f"UNKNOWN: the daemon does not report a known feed state ({state!r})"
    tone, line = FEED_STATES[state]
    if state == "ok":
        acked, age = feed.get("acked"), feed.get("last_acked_age_s")
        if type(acked) is not int or type(age) not in (int, float) or not age >= 0:
            return "unknown", "UNKNOWN: feed says ok without valid counts"
        return tone, f"ok: {acked} received by the server, storage unproven; last {int(age)}s ago"
    reason = feed.get("reason") or feed.get("last_error")
    return tone, f"{line} ({reason})" if reason else line
