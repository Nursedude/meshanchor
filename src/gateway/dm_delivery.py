"""Bridged DM reply outcomes, on disk — BIC-2 MA slice 1b (ROADMAP gate 3).

Slice 1a ended every bridged "@contact" reply DM in an outcome notice on the
requester's mesh. Those outcomes lived only in memory and in the notice
itself. This module keeps ONE row per reply, so the operator can list them
in-app (``/api/gateway/dm_delivery``, the Delivery screen) after the fact
and across a restart.

The row lives in the same SQLite file as ``delivery_counters`` (writer: the
gateway daemon; reader: the map daemon). No message text is stored: names,
outcome, timings, and a reason that is a companion word or an exception TYPE.

THE SEAM (review r2: two rounds found a reply path with no row): the row is
opened when the handler ACCEPTS the reply (``accept`` in ``send_text``), and
its id rides in the reply context through the queue. Every later path only
CLOSES that row. A path that never closes it — a cancelled send, a branch
nobody wired — leaves an open row that reads ``queued`` / ``waiting`` and
then ``unknown``: never zero rows, never two.

Honesty rules the reader can rely on:

* An open row past its bound reads ``unknown``: accepted but never aired
  past ``QUEUED_MAX_S``, or aired with no outcome past ``window_s +
  GRACE_S``. Never delivered, never failed.
* ``no_receipt`` = no ACK within the window: UNKNOWN delivery, not loss. A
  late ACK overwrites it with ``late``. ``send_error`` = the send call itself
  failed: it may still have aired.
* The READER never creates the store (review r2 I2). A file, table or writer
  mark that is missing means no MeshCore writer opened the store here — the
  reader says so (``StoreNotInitialised``), it never answers "no replies".
* Names and reasons are mesh-authored: stored and shown through
  ``printable`` (review r2 I1 — a NUL broke the whole Delivery screen).

Known residuals: (hfm #6) queued/waiting vs unknown compares wall-clock
stamps with now — a clock step moves the boundary; elapsed times come from
the watch's own monotonic clock (1a). Writes fail fast (0.5 s) but there is
no breaker: N expiries under a held lock stall the loop N × 0.5 s (r2 N2).
A failed ``aired`` write leaves an aired DM reading ``queued`` until its
outcome closes it or QUEUED_MAX_S makes it ``unknown`` (r4). The reader's
connect_tuned sets WAL, so a ZERO-BYTE file gains a header on read (it still
reads StoreNotInitialised); an existing non-WAL file is switched (r3/r4).
meshcore_py's send() waits for ANY ERROR event, uncorrelated: an ERR frame
from a concurrent companion command could read as this DM's refusal (r5,
REASONED). A DB deleted under a running writer reads "no writer" until the
gateway restarts. Connections close at GC, not explicitly (the
delivery_counters pattern; they hold no lock).

1c (operator grilling 12-12): the row keeps the QUERY and records whom it
resolved to (``resolved_name`` + ``resolved_pk``, 8 hex) — ``""`` when it
None means NOT RECORDED — a pre-1c row, a row not yet resolved, or one that
resolved to nobody (its outcome, ``no_contact``/``ambiguous``, says why).
Never ``""`` for "nobody" (review r1 #1: it overlapped a real, nameless
resolution). A resolved contact with an unusable key stores pk ``""``. The
reader never upgrades; the writer ALTERs in place, old rows reading NULL. Pre-existing (1a): tx_guard
refusal / not-connected at the worker / send_msg raising send no mesh
notice; `_companion_refused` logs the companion's raw error text to the
journal.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.db_helpers import connect_tuned
from utils.live_store_guard import refuse_live_store

GRACE_S = 30.0
"""Past ``window_s`` an aired row may still be closing (the sweep runs once
per loop pass). After window + GRACE_S an open aired row is ``unknown``."""

QUEUED_MAX_S = 120.0
"""An accepted reply waits for the send worker; past this, never aired and
never closed (a cancelled send, the bridge going down) reads ``unknown``."""

RING_CAP = 500
"""Rows kept; prune-on-insert, oldest first."""

WRITE_BUSY_TIMEOUT_S = 0.5
"""Writes run on the MeshCore handler's asyncio loop (review r1): a locked
DB must fail fast — the caller witnesses it — never stall radio RX for
connect_tuned's default 30 s. A row left open by a failed close reads
``unknown``, which is the honest reading."""

NAME_MAX = 64
REASON_MAX = 60

_REASON_OK = re.compile(r"[A-Za-z0-9_ .\-]{1,60}")     # fullmatch only
UNRECORDABLE = "unrecordable reason"


def reason_word(value: Any) -> str:
    """The store keeps a reason only as a short plain word (letters, digits,
    space, _ . -): our fixed phrases, exception TYPE names, companion tokens.
    Anything else — quotes, brackets, colons, newlines, length — is free text
    that could quote a message: stored as UNRECORDABLE (review r5, the store
    half of the no-text seam)."""
    s = "" if value is None else str(value)
    if s == "":
        return ""
    return s if _REASON_OK.fullmatch(s) else UNRECORDABLE

OUTCOMES = frozenset({
    "delivered",       # ACK inside the window
    "late",            # ACK after the window (from the late ring)
    "no_receipt",      # no ACK within the window — UNKNOWN, not loss
    "cannot_confirm",  # ack slot overwritten / same code twice
    "refused",         # the companion's device ERR frame for the send
    "no_contact",      # the address resolved to no MeshCore contact
    "ambiguous",       # the address matched more than one contact — not
                       # sent, never a guess (1c Q3)
    "unwatchable",     # aired, but no ack code to correlate
    "not_sent",        # provably not handed to the radio: not connected,
                       # queue full, tx_guard refusal, contact lookup error
    "send_error",      # the send call failed, or the companion did not
                       # answer in time — may still have aired (r3)
})

STATUSES = OUTCOMES | {"queued", "waiting", "unknown"}

#: The notice leg (1d Q5/Q6): what became of the outcome notice to the
#: requester. ``sent`` until the LXMF receipt says ``delivered`` / ``failed``;
#: ``undeliverable`` = no private path (identity unknown past the bound);
#: ``held`` = a relayed-mesh requester we have no private path to yet.
#: NULL = not recorded (a pre-1d row, or no notice yet) — never a state.
NOTICE_STATES = frozenset({"sent", "delivered", "failed", "undeliverable",
                           "held"})

WRITER_KEY = "writer_started_ts"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dm_outcomes ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " ts_accepted REAL NOT NULL,"
    " ts_aired REAL,"
    " contact TEXT NOT NULL DEFAULT '',"
    " origin TEXT NOT NULL DEFAULT '',"
    " window_s REAL,"
    " outcome TEXT,"
    " reason TEXT NOT NULL DEFAULT '',"
    " elapsed_s REAL,"
    " ts_outcome REAL,"
    " resolved_name TEXT,"
    " resolved_pk TEXT,"
    " notice TEXT,"
    " notice_reason TEXT"
    ")",
    "CREATE TABLE IF NOT EXISTS dm_meta ("
    " key TEXT PRIMARY KEY, value REAL NOT NULL)",
)


class StoreNotInitialised(LookupError):
    """No MeshCore writer has opened the reply store at this path."""


def printable(value: Any, limit: int) -> str:
    """Mesh-authored text made safe to store and to render: every
    non-printable code point (NUL, ESC, other controls, lone surrogates)
    becomes '?', then the result is capped."""
    s = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return s[:limit]


#: columns added after 1b — a store created before them is ALTERed in place
_ADDED_COLUMNS = (
    ("resolved_name", "TEXT"),      # NULL on old rows = not recorded
    ("resolved_pk", "TEXT"),
    ("notice", "TEXT"),             # 1d: NULL = not recorded
    ("notice_reason", "TEXT"),
)

_PK8 = re.compile(r"[0-9a-f]{1,8}")


def _columns(conn: sqlite3.Connection) -> set:
    return {r[1] for r in conn.execute("PRAGMA table_info(dm_outcomes)")}


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the tables on ``conn`` (caller commits). Idempotent; upgrades
    a pre-1c table in place. WRITER side only — the reader never calls
    this."""
    for stmt in _SCHEMA:
        conn.execute(stmt)
    have = _columns(conn)
    for name, decl in _ADDED_COLUMNS:
        if name not in have:
            conn.execute(f"ALTER TABLE dm_outcomes ADD COLUMN {name} {decl}")


def _resolution(name: Any, pk: Any) -> tuple:
    """(name, pk) as stored: (None, None) when nothing was resolved."""
    if name is None and pk is None:
        return (None, None)
    return (printable("" if name is None else name, NAME_MAX), _pk8(pk))


def _pk8(value: Any) -> str:
    """A resolved key prefix is stored only as 1–8 lowercase hex; anything
    else is "" (resolved, key unusable)."""
    s = "" if value is None else str(value)
    return s if _PK8.fullmatch(s) else ""


def default_db_path() -> Path:
    from gateway.delivery_counters import default_db_path as _p
    return _p()


class DmDeliveryStore:
    """One row per bridged reply DM. Open-per-call connections (WAL).

    ``writer=True`` (the gateway handler) creates the schema and stamps the
    writer mark. ``writer=False`` (the map's endpoint) creates NOTHING: a
    missing file, table or mark raises :class:`StoreNotInitialised`.
    """

    def __init__(self, *, db_path: Optional[Path] = None,
                 ring_cap: int = RING_CAP, writer: bool = True) -> None:
        self._db_path = Path(db_path) if db_path else default_db_path()
        self._ring_cap = int(ring_cap)
        self._lock = threading.Lock()
        self._writer = bool(writer)
        if not self._writer:
            return
        refuse_live_store(self._db_path, "MESHANCHOR_DELIVERY_COUNTERS_DB")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, connect_tuned(self._db_path) as conn:
            init_schema(conn)
            conn.execute(
                "INSERT INTO dm_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (WRITER_KEY, time.time()))
            conn.commit()

    # ── writer ──────────────────────────────────────────────────

    def accept(self, contact: str, origin: str, *,
               ts: Optional[float] = None) -> int:
        """The handler accepted a reply. Returns its row id (status
        ``queued`` until it airs or closes)."""
        return self._insert(contact, origin, None, None, None, "", ts)

    def resolved(self, row_id: int, name: str, pk8: str) -> None:
        """The reply's query resolved to this contact (1c Q7). A row that is
        not there raises LookupError."""
        self._update(row_id, "resolved_name=?, resolved_pk=?",
                     _resolution("" if name is None else name,
                                 "" if pk8 is None else pk8))

    def aired(self, row_id: int, *, window_s: float,
              ts: Optional[float] = None) -> None:
        """The radio took the send; its ack window starts now."""
        ts = time.time() if ts is None else ts
        self._update(row_id, "ts_aired=?, window_s=?", (ts, float(window_s)))

    def open(self, contact: str, origin: str, *, window_s: float,
             ts: Optional[float] = None,
             resolved_name: Optional[str] = None,
             resolved_pk: Optional[str] = None) -> int:
        """accept + aired in one row (fallback: no row from accept)."""
        ts = time.time() if ts is None else ts
        return self._insert(contact, origin, ts, float(window_s), None, "", ts,
                            resolved_name=resolved_name,
                            resolved_pk=resolved_pk)

    def close(self, row_id: int, outcome: str, *,
              elapsed_s: Optional[float] = None, reason: str = "",
              ts: Optional[float] = None) -> None:
        """Set (or overwrite: no_receipt → late) a row's outcome. A row that
        is not there raises LookupError — never a silent no-op (r2 N5)."""
        self._check(outcome)
        self._update(
            row_id, "outcome=?, reason=?, elapsed_s=?, ts_outcome=?",
            (outcome, reason_word(reason), elapsed_s,
             time.time() if ts is None else ts))

    def record(self, contact: str, origin: str, outcome: str, *,
               reason: str = "", ts: Optional[float] = None,
               elapsed_s: Optional[float] = None,
               resolved_name: Optional[str] = None,
               resolved_pk: Optional[str] = None) -> int:
        """A reply with no accepted row whose outcome is already known
        (fallback): one row, closed at birth."""
        self._check(outcome)
        return self._insert(contact, origin, None, None, outcome, reason, ts,
                            elapsed_s=elapsed_s, resolved_name=resolved_name,
                            resolved_pk=resolved_pk)

    def notice(self, row_id: int, state: str, *, reason: str = "") -> None:
        """Set (or overwrite: sent → delivered/failed) the notice leg of a
        row (1d Q6). An unknown state raises ValueError; a row that is not
        there raises LookupError."""
        if state not in NOTICE_STATES:
            raise ValueError(f"unknown DM notice state {state!r}")
        self._update(row_id, "notice=?, notice_reason=?",
                     (state, reason_word(reason)))

    def _insert(self, contact: str, origin: str, ts_aired: Optional[float],
                window_s: Optional[float], outcome: Optional[str],
                reason: str, ts: Optional[float],
                elapsed_s: Optional[float] = None,
                resolved_name: Optional[str] = None,
                resolved_pk: Optional[str] = None) -> int:
        ts = time.time() if ts is None else ts
        with self._lock, self._write_conn() as conn:
            cur = conn.execute(
                "INSERT INTO dm_outcomes(ts_accepted, ts_aired, contact, "
                "origin, window_s, outcome, reason, ts_outcome, elapsed_s, "
                "resolved_name, resolved_pk) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ts, ts_aired, printable(contact, NAME_MAX),
                 printable(origin, NAME_MAX), window_s, outcome,
                 reason_word(reason), ts if outcome else None, elapsed_s,
                 *_resolution(resolved_name, resolved_pk)))
            rid = int(cur.lastrowid)
            conn.execute("DELETE FROM dm_outcomes WHERE id <= ?",
                         (rid - self._ring_cap,))
            conn.commit()
        return rid

    def _update(self, row_id: int, sets: str, params: tuple) -> None:
        with self._lock, self._write_conn() as conn:
            cur = conn.execute(
                f"UPDATE dm_outcomes SET {sets} WHERE id=?",
                (*params, int(row_id)))
            conn.commit()
        if cur.rowcount != 1:
            raise LookupError(f"DM reply row {row_id} is not in the store "
                              f"(pruned, or the DB was recreated)")

    def _write_conn(self):
        if not self._writer:
            raise PermissionError("read-only DM delivery store")
        return connect_tuned(self._db_path,
                             busy_timeout_seconds=WRITE_BUSY_TIMEOUT_S)

    @staticmethod
    def _check(outcome: str) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown DM outcome {outcome!r}")

    # ── reader ──────────────────────────────────────────────────

    def writer_started_ts(self) -> float:
        """When a MeshCore writer last opened this store. Raises
        StoreNotInitialised when none ever did (file, table or mark)."""
        with self._read_conn() as conn:
            row = conn.execute("SELECT value FROM dm_meta WHERE key=?",
                               (WRITER_KEY,)).fetchone()
        if row is None:
            raise StoreNotInitialised("no MeshCore writer mark in the store")
        return float(row[0])

    def recent(self, *, now: Optional[float] = None,
               limit: int = 50) -> List[Dict[str, Any]]:
        """Newest first, each with a derived ``status``."""
        now = time.time() if now is None else now
        with self._read_conn() as conn:
            # a pre-1c table (the writer not yet restarted) reads None:
            # "not recorded", never "" ("resolved to nobody")
            have = _columns(conn)
            resolved = ("resolved_name, resolved_pk"
                        if {"resolved_name", "resolved_pk"} <= have
                        else "NULL, NULL")
            # a pre-1d table reads None: the notice was not recorded
            notice = ("notice, notice_reason"
                      if {"notice", "notice_reason"} <= have
                      else "NULL, NULL")
            rows = conn.execute(
                "SELECT id, ts_accepted, ts_aired, contact, origin, window_s,"
                f" outcome, reason, elapsed_s, ts_outcome, {resolved},"
                f" {notice} "
                "FROM dm_outcomes ORDER BY id DESC LIMIT ?",
                (int(limit),)).fetchall()
        out = []
        for (rid, ts_acc, ts_aired, contact, origin, window_s, outcome,
             reason, elapsed_s, ts_outcome, r_name, r_pk, n_state,
             n_reason) in rows:
            out.append({
                "id": rid, "ts_accepted": ts_acc, "ts_aired": ts_aired,
                "contact": contact, "origin": origin, "window_s": window_s,
                "status": outcome or open_status(ts_acc, ts_aired,
                                                 window_s, now),
                "reason": reason, "elapsed_s": elapsed_s,
                "ts_outcome": ts_outcome,
                "resolved_name": r_name, "resolved_pk": r_pk,
                "notice": n_state, "notice_reason": n_reason,
            })
        return out

    def _read_conn(self) -> sqlite3.Connection:
        """Open WITHOUT creating anything: a missing file or table is
        StoreNotInitialised, not an empty store."""
        if not self._db_path.is_file():
            raise StoreNotInitialised(f"no store file at {self._db_path}")
        conn = connect_tuned(self._db_path)
        try:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        except Exception:
            conn.close()
            raise
        if not {"dm_outcomes", "dm_meta"} <= names:
            conn.close()
            raise StoreNotInitialised("the reply tables are not in the store")
        return conn


def open_status(ts_accepted: float, ts_aired: Optional[float],
                window_s: Optional[float], now: float) -> str:
    """The status of a row with no outcome yet."""
    if ts_aired is None:
        return "queued" if now <= ts_accepted + QUEUED_MAX_S else "unknown"
    if window_s is not None and now <= ts_aired + window_s + GRACE_S:
        return "waiting"
    return "unknown"
