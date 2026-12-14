"""One process-wide WAL anchor seam in utils.db_helpers (REL-1 SD writes, 2026-12-13).

MeshAnchor twin of MeshForge 372ad124 (seam + Fable r1/r2 folds); MA owners:
queue, node_history via the map service, fleet_history via fleet_collector.

The same defect lived in >= 6 SQLite consumers across both twins: each opens
``connect_tuned(path)`` per use and closes it, nothing else holds the DB, so
every close is the LAST close -> SQLite checkpoints, unlinks -wal/-shm, and
the next open rebuilds a 32 KB -shm. Measured 12-13 15:55-15:57 per 120 s:
meshanchor-server fleet_history 22 / node_history 16; moc gateway_sessions 8 /
node_history 5 / gateway_correlation 4 / traffic_capture 3. The queue got a
private fix first (9b480ea1 / MA fdb44a8f); a third private copy would be the
"same defect kind twice -> find the seam" rule failing.

The seam: a refcounted anchor keyed by the resolved path. A long-lived owner
holds it once; every existing per-use ``connect_tuned(path)`` call site keeps
working unchanged and stops churning the sidecars.

Durability by construction: before the anchor, each last close checkpointed,
so every commit reached the card. With an anchor held a per-use close no
longer checkpoints, so ``connect_tuned`` gives anchored paths
synchronous=FULL (fsync per commit) — never fewer syncs than today.

Tests pin the MECHANISM (sidecars survive a use cycle), not bytes: on a tmpfs
CI runner write_bytes reads 0 regardless.
"""

import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from utils import db_helpers
from utils.db_helpers import connect_tuned


# Late-bound so a missing seam fails each test on its own (red per test, the
# control still green) instead of one collection error that proves nothing.
def hold_wal_anchor(path):
    return db_helpers.hold_wal_anchor(path)


def release_wal_anchor(path):
    return db_helpers.release_wal_anchor(path)


def wal_anchor_held(path):
    return db_helpers.wal_anchor_held(path)


def wal_anchor_failures():
    return db_helpers.wal_anchor_failures()


def _sidecars(db: Path):
    return (db.with_name(db.name + "-wal").exists(),
            db.with_name(db.name + "-shm").exists())


def _use_once(db: Path, write: bool = False):
    conn = connect_tuned(db)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        if write:
            conn.execute("INSERT INTO t VALUES (1)")
        conn.execute("SELECT COUNT(*) FROM t").fetchone()
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "seam.db"
    yield p
    if not hasattr(db_helpers, "wal_anchor_held"):
        return                              # seam absent: the test itself is the red
    # A test that leaks an anchor leaks an fd into every later test in the
    # process: fail it here, then clean up so the leak cannot cascade.
    leaked = wal_anchor_held(p)
    while wal_anchor_held(p):
        release_wal_anchor(p)
    assert not leaked, "test left a WAL anchor held"


def test_control_unanchored_use_cycle_leaves_no_sidecars(db):
    """The churn is real here; otherwise the anchor tests pass vacuously."""
    _use_once(db, write=True)
    assert _sidecars(db) == (False, False)


def test_held_path_keeps_sidecars_across_use_cycles_then_release_removes(db):
    _use_once(db)
    assert hold_wal_anchor(db) is True
    assert wal_anchor_held(db)
    for i in range(3):
        _use_once(db, write=bool(i % 2))
        assert _sidecars(db) == (True, True), \
            "a per-use close was the LAST close: -wal/-shm rebuilt every use"
    release_wal_anchor(db)
    assert not wal_anchor_held(db)
    assert _sidecars(db) == (False, False), "release did not close the anchor"


def test_refcount_two_owners_one_anchor(db):
    """Two long-lived owners of one DB (e.g. daemon + bridge on node_history):
    the first release must not pull the anchor from under the second."""
    _use_once(db)
    assert hold_wal_anchor(db) and hold_wal_anchor(db)
    release_wal_anchor(db)
    assert wal_anchor_held(db)
    _use_once(db)
    assert _sidecars(db) == (True, True)
    release_wal_anchor(db)
    assert not wal_anchor_held(db)
    assert _sidecars(db) == (False, False)


def test_unbalanced_release_is_a_noop_not_a_negative_count(db):
    release_wal_anchor(db)                    # never held
    assert not wal_anchor_held(db)
    assert hold_wal_anchor(db)
    release_wal_anchor(db)
    release_wal_anchor(db)                    # one too many
    assert hold_wal_anchor(db)                # a count of -1 would leave it unheld
    assert wal_anchor_held(db)
    release_wal_anchor(db)


def test_path_spellings_resolve_to_one_anchor(db, monkeypatch):
    """str, Path, and a relative spelling of the same file are ONE key — a
    hold under one spelling must anchor connects under another."""
    monkeypatch.chdir(db.parent)
    _use_once(db)
    assert hold_wal_anchor(str(db))
    try:
        assert wal_anchor_held(db)
        assert wal_anchor_held(Path(db.name))
        _use_once(Path(db.name))
        assert _sidecars(db) == (True, True)
    finally:
        release_wal_anchor(Path(db.name))
    assert not wal_anchor_held(db)


def test_anchored_connects_are_synchronous_full_unanchored_stay_normal(db):
    _use_once(db)
    conn = connect_tuned(db)
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1   # NORMAL
    finally:
        conn.close()
    hold_wal_anchor(db)
    try:
        conn = connect_tuned(db)
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2, \
                "anchored path left at NORMAL: commits unsynced until checkpoint"
        finally:
            conn.close()
    finally:
        release_wal_anchor(db)


def test_anchor_never_pins_the_wal(db):
    """An anchor inside a read transaction would starve every checkpoint."""
    _use_once(db)
    hold_wal_anchor(db)
    try:
        for _ in range(3):
            _use_once(db, write=True)
        conn = connect_tuned(db)
        try:
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()
        assert busy == 0, "the anchor pinned the WAL: checkpoint blocked"
    finally:
        release_wal_anchor(db)


def test_release_from_another_thread(db):
    """Owners stop on whatever thread runs shutdown."""
    _use_once(db)
    hold_wal_anchor(db)
    errs = []

    def rel():
        try:
            release_wal_anchor(db)
        except Exception as e:          # pragma: no cover - the failure path
            errs.append(e)

    t = threading.Thread(target=rel)
    t.start()
    t.join(5)
    assert errs == [] and not wal_anchor_held(db)
    assert _sidecars(db) == (False, False)


def test_open_failure_is_counted_and_never_breaks_the_caller(db, monkeypatch):
    """An optimisation lost, not an outage: hold says False, the failure is
    counted (honest_failure_modes #9), per-use connects keep working, and a
    balancing release after a failed hold is harmless."""
    _use_once(db)
    before = wal_anchor_failures()
    real = db_helpers.sqlite3.connect

    def refuse(*a, **k):
        raise db_helpers.sqlite3.OperationalError("planted anchor failure")

    monkeypatch.setattr(db_helpers.sqlite3, "connect", refuse)
    assert hold_wal_anchor(db) is False
    monkeypatch.setattr(db_helpers.sqlite3, "connect", real)
    assert wal_anchor_failures() == before + 1
    assert not wal_anchor_held(db)
    _use_once(db, write=True)                 # still works per-use
    release_wal_anchor(db)                    # owner's stop path: harmless
    assert not wal_anchor_held(db)


def test_readonly_uri_connect_on_an_anchored_path(db):
    """mode=ro readers still open on an anchored path (no file-writing pragma)."""
    _use_once(db, write=True)
    hold_wal_anchor(db)
    try:
        conn = connect_tuned(f"file:{db}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        release_wal_anchor(db)


def test_concurrent_hold_release_ends_balanced(db):
    """8 threads x 50 hold/release pairs: no anchor left, sidecars gone."""
    _use_once(db)
    errs = []

    def worker():
        try:
            for _ in range(50):
                if hold_wal_anchor(db):
                    _use_once(db)
                    release_wal_anchor(db)
        except Exception as e:          # pragma: no cover - the failure path
            errs.append(e)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert errs == []
    assert not wal_anchor_held(db)
    assert _sidecars(db) == (False, False)


def test_queue_hold_open_rides_the_seam(tmp_path):
    """ONE implementation: PersistentMessageQueue.hold_open is the seam, not a
    private second anchor (the 9b480ea1 copy moves onto it)."""
    from gateway.message_queue import PersistentMessageQueue
    p = tmp_path / "q.db"
    q = PersistentMessageQueue(db_path=str(p))
    q.hold_open()
    try:
        assert wal_anchor_held(p), "queue holds a private anchor, not the seam"
    finally:
        q.release()
    assert not wal_anchor_held(p)


def test_queue_whose_hold_failed_never_releases_another_owners_hold(tmp_path, monkeypatch):
    """A failed hold owns no count. If the queue released anyway it would pull
    the anchor from under a DIFFERENT owner of the same DB (refcount theft)."""
    from gateway.message_queue import PersistentMessageQueue
    p = tmp_path / "q.db"
    q = PersistentMessageQueue(db_path=str(p))
    real = db_helpers.connect_tuned

    def refuse_anchor(path, **kw):
        if kw.get("check_same_thread") is False:
            raise db_helpers.sqlite3.OperationalError("planted")
        return real(path, **kw)

    monkeypatch.setattr(db_helpers, "connect_tuned", refuse_anchor)
    q.hold_open()                                # fails, counted
    monkeypatch.setattr(db_helpers, "connect_tuned", real)
    assert hold_wal_anchor(p)                    # another owner holds it
    try:
        q.release()
        assert wal_anchor_held(p), "queue released a hold it never owned"
    finally:
        release_wal_anchor(p)
    assert not wal_anchor_held(p)


def test_queue_release_landing_mid_open_drops_only_its_own_hold(tmp_path, monkeypatch):
    """stop_processing racing hold_open's (unlocked) open: the stop must win —
    the queue ends unheld, and the other owner's hold survives."""
    from gateway.message_queue import PersistentMessageQueue
    p = tmp_path / "q.db"
    q = PersistentMessageQueue(db_path=str(p))
    assert hold_wal_anchor(p)                    # the other owner
    real = db_helpers.hold_wal_anchor

    def hold_then_race(path):
        ok = real(path)
        q.release()                              # the racing stop, mid-open
        return ok

    import gateway.message_queue as mq
    monkeypatch.setattr(mq, "hold_wal_anchor", hold_then_race)
    try:
        q.hold_open()
        assert q._wal_anchor is None, "a stopped queue kept its share"
        assert wal_anchor_held(p), "the race released the other owner's hold"
        release_wal_anchor(p)
        assert not wal_anchor_held(p), "the queue's cancelled hold leaked a count"
    finally:
        while wal_anchor_held(p):
            release_wal_anchor(p)


def test_node_history_holds_only_when_asked(tmp_path):
    """Many short-lived readers build a NodeHistoryDB (TUI, reports,
    analytics): only the one long-lived writer opts in."""
    from utils.node_history import NodeHistoryDB
    p = tmp_path / "node_history.db"
    NodeHistoryDB(db_path=p)
    assert not wal_anchor_held(p), "a plain reader took a process-life anchor"
    db = NodeHistoryDB(db_path=p, hold_anchor=True)
    try:
        assert wal_anchor_held(p)
    finally:
        db.close()
    assert not wal_anchor_held(p)
    db.close()                                     # idempotent


@pytest.mark.parametrize("persist", [False, True])
def test_map_collector_anchor_follows_the_one_writer_flag(tmp_path, persist):
    """persist_cache=True is the map service, the ONE node_history writer; every
    other MapDataCollector (TUI, reports) must not hold for its lifetime."""
    from utils.map_data_collector import MapDataCollector
    c = MapDataCollector(cache_dir=tmp_path, enable_history=True,
                         persist_cache=persist)   # MA: no config_dir parameter
    p = tmp_path / "node_history.db"
    try:
        assert c._history is not None
        assert wal_anchor_held(p) is persist
    finally:
        c._history.close()
    assert not wal_anchor_held(p)


# ── Fable seam r1 folds (12-13) ─────────────────────────────────────────────

def test_writer_in_another_process_than_the_holder_gets_full(tmp_path):
    """r1 F1: anchors are per-process. A TUI writing node_history.db while the
    MAP SERVICE holds it must still fsync each commit: its close is not the
    last, so NORMAL would leave the commit unsynced (measured 28 → 0 syncs)."""
    import subprocess, time
    p = tmp_path / "x.db"
    _use_once(p)
    ready = tmp_path / "ready"
    script = tmp_path / "holder.py"
    script.write_text(
        "import sqlite3, sys, pathlib\n"
        "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "c.execute('PRAGMA journal_mode=WAL'); c.execute('SELECT 1').fetchone()\n"
        "pathlib.Path(sys.argv[2]).touch()\n"
        "sys.stdin.read()\n")
    holder = subprocess.Popen([sys.executable, "-I", str(script), str(p), str(ready)],
                              stdin=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert holder.poll() is None, "holder process died"
            assert time.monotonic() < deadline, "holder never became ready"
            time.sleep(0.05)
        assert not wal_anchor_held(p)              # nothing held in THIS process
        conn = connect_tuned(p)
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2, \
                "a shared open stayed NORMAL: its commits never reach the card"
        finally:
            conn.close()
    finally:
        holder.stdin.close()
        holder.wait(10)


def test_an_anchor_on_one_db_leaves_other_dbs_normal(tmp_path):
    """r1 P8: FULL is per shared DB, never 'every DB once any anchor exists'."""
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    _use_once(a)
    _use_once(b)
    assert hold_wal_anchor(a)
    try:
        conn = connect_tuned(b)
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        release_wal_anchor(a)


@pytest.mark.parametrize("spelling", ["rw-uri", "plain-path-uri"])
def test_uri_writers_on_an_anchored_db_get_full(db, spelling):
    """r1 P6/F6: rw-URI writers, and a plain path passed with uri=True."""
    _use_once(db)
    hold_wal_anchor(db)
    try:
        target = f"file:{db}?mode=rw" if spelling == "rw-uri" else str(db)
        conn = connect_tuned(target, uri=True)
        try:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        finally:
            conn.close()
    finally:
        release_wal_anchor(db)


def test_the_anchor_is_autocommit(db):
    """r1 P5: the anchor is opened with isolation_level=None, so no implicit
    BEGIN can ever leave it inside a transaction pinning the WAL."""
    _use_once(db)
    hold_wal_anchor(db)
    try:
        assert db_helpers.wal_anchor_connection(db).isolation_level is None
    finally:
        release_wal_anchor(db)


def test_unusable_path_never_raises_into_an_owner(tmp_path):
    """r1 F5: realpath raises ValueError on a NUL byte — hold must say False,
    never raise out of an owner's start path."""
    bad = str(tmp_path / "a\0b.db")
    assert hold_wal_anchor(bad) is False
    assert wal_anchor_held(bad) is False
    release_wal_anchor(bad)


def test_queue_hold_re_asked_during_a_cancelled_open_is_kept(tmp_path, monkeypatch):
    """r1 F4: release() lands mid-open (cancelled), then hold_open() is asked
    again before the open finishes: the queue must end up holding."""
    from gateway.message_queue import PersistentMessageQueue
    import gateway.message_queue as mq
    p = tmp_path / "q.db"
    q = PersistentMessageQueue(db_path=str(p))
    real = db_helpers.hold_wal_anchor

    def hold_with_race(path):
        ok = real(path)
        q.release()        # stop lands mid-open -> cancelled
        q.hold_open()      # start again before the first open returns
        return ok

    monkeypatch.setattr(mq, "hold_wal_anchor", hold_with_race)
    q.hold_open()
    try:
        assert q._wal_anchor is not None, "the re-asked hold was silently dropped"
        assert wal_anchor_held(p)
    finally:
        q.release()
    assert not wal_anchor_held(p)




def test_fleet_collector_daemon_holds_fleet_history_and_releases_on_exit(tmp_path, monkeypatch):
    """MA owner: the fleet_collector daemon is fleet_history's one long-lived
    writer (meshanchor-server: 22 -wal/-shm CREATEs / 120 s, 12-13). main()
    holds across run_loop and releases when it returns."""
    from monitoring import fleet_collector
    p = tmp_path / "fleet_history.db"
    seen = {}

    def fake_loop(**kw):
        seen["held"] = wal_anchor_held(p)
        return 0

    monkeypatch.setattr(fleet_collector, "run_loop", fake_loop)
    monkeypatch.setattr(fleet_collector.signal, "signal", lambda *a: None)
    assert fleet_collector.main(["--db-path", str(p)]) == 0
    assert seen["held"] is True, "fleet_history runs connect-per-use under its daemon"
    assert not wal_anchor_held(p), "the daemon's anchor outlived main()"


def test_fleet_collector_releases_even_when_the_loop_raises(tmp_path, monkeypatch):
    from monitoring import fleet_collector
    p = tmp_path / "fleet_history.db"

    def boom(**kw):
        raise RuntimeError("planted loop crash")

    monkeypatch.setattr(fleet_collector, "run_loop", boom)
    monkeypatch.setattr(fleet_collector.signal, "signal", lambda *a: None)
    with pytest.raises(RuntimeError):
        fleet_collector.main(["--db-path", str(p)])
    assert not wal_anchor_held(p)


# ── Fable MA seam r1 folds (12-13) ──────────────────────────────────────────

@pytest.mark.parametrize("bad", ["parent-is-a-file", "corrupt-db"])
def test_fleet_collector_survives_an_unopenable_db_at_start(tmp_path, monkeypatch, bad):
    """r1 F1: init_db ran unguarded before the loop, so a read-only SD / full
    disk / corrupt DB crashed main() at startup (crash-loop under
    Restart=always) where the old code logged per cycle and kept running."""
    from monitoring import fleet_collector
    if bad == "parent-is-a-file":
        (tmp_path / "notadir").write_text("x")
        p = tmp_path / "notadir" / "fleet_history.db"
    else:
        p = tmp_path / "fleet_history.db"
        p.write_bytes(os.urandom(8192))
    ran = []
    monkeypatch.setattr(fleet_collector, "run_loop", lambda **kw: ran.append(1) or 0)
    monkeypatch.setattr(fleet_collector.signal, "signal", lambda *a: None)
    assert fleet_collector.main(["--db-path", str(p)]) == 0
    assert ran == [1], "the collector loop never started"
    assert not wal_anchor_held(p)


def test_fleet_collector_never_releases_a_hold_it_did_not_get(tmp_path, monkeypatch):
    """r1 P15: a failed hold owns no count; release must not be called."""
    from monitoring import fleet_collector
    import utils.db_helpers as dh
    released = []
    monkeypatch.setattr(dh, "hold_wal_anchor", lambda path: False)
    monkeypatch.setattr(dh, "release_wal_anchor", lambda path: released.append(path))
    monkeypatch.setattr(fleet_collector, "run_loop", lambda **kw: 0)
    monkeypatch.setattr(fleet_collector.signal, "signal", lambda *a: None)
    assert fleet_collector.main(["--db-path", str(tmp_path / "f.db")]) == 0
    assert released == []


def test_daemon_node_tracker_holds_node_history_and_stop_releases(monkeypatch):
    """r1 F2: the daemon's NodeTrackerService is a second long-lived
    node_history writer (30 s flush); with the map down its churn returned."""
    import daemon
    import utils.node_history as nh
    made = []

    class FakeHistory:
        def __init__(self, **kw):
            self.kw, self.closed = kw, False
            made.append(self)

        def close(self):
            self.closed = True

        def record_observations(self, features):
            return 0

    class FakeTracker:
        def stop(self, timeout=None):
            pass

    monkeypatch.setattr(nh, "NodeHistoryDB", FakeHistory)
    import gateway.node_tracker as nt
    monkeypatch.setattr(nt, "get_node_tracker", lambda: FakeTracker())
    svc = daemon.NodeTrackerService()
    svc.start()
    try:
        assert made and made[-1].kw.get("hold_anchor") is True, \
            "the daemon's node_history writer runs connect-per-use"
    finally:
        svc.stop(timeout=2)
    assert made[-1].closed, "stop() left the daemon's anchor held"


def _daemon_with_fakes(monkeypatch, *, close_raises=False):
    import daemon
    import utils.node_history as nh
    import gateway.node_tracker as nt
    order, made = [], []

    class FakeHistory:
        def __init__(self, **kw):
            made.append(self)

        def close(self):
            order.append("history.close")
            if close_raises:
                raise RuntimeError("planted close failure")

        def record_observations(self, features):
            return 0

    class FakeTracker:
        def stop(self, timeout=None):
            order.append("tracker.stop")

    monkeypatch.setattr(nh, "NodeHistoryDB", FakeHistory)
    monkeypatch.setattr(nt, "get_node_tracker", lambda: FakeTracker())
    return daemon.NodeTrackerService(), order, made


@pytest.mark.parametrize("close_raises", [False, True])
def test_daemon_stop_closes_history_before_tracker_and_tracker_always_stops(monkeypatch, close_raises):
    """r2 PF2d + N2: tracker.stop is the authoritative node-cache flush — it
    must run even if the history close raises, and the anchor goes first."""
    svc, order, _ = _daemon_with_fakes(monkeypatch, close_raises=close_raises)
    svc.start()
    svc.stop(timeout=2)
    assert order == ["history.close", "tracker.stop"]


def test_daemon_stop_closes_history_even_when_the_writer_join_times_out(monkeypatch):
    """r2 PF2c: a flush thread still inside a write past the join budget must
    not keep the daemon's anchor (closing under a live writer is safe — r2
    ran it: the writer committed, integrity ok)."""
    import threading
    svc, order, _ = _daemon_with_fakes(monkeypatch)
    svc.start()
    gate = threading.Event()
    stuck = threading.Thread(target=gate.wait, args=(10,), daemon=True)
    stuck.start()
    svc._writer_thread = stuck                      # a writer that will not join
    try:
        svc.stop(timeout=0.05)
        assert stuck.is_alive()
        assert "history.close" in order, "join timeout skipped the anchor release"
    finally:
        gate.set()
        stuck.join(5)


def test_daemon_start_failure_after_the_hold_releases_it(monkeypatch):
    """r2 N3: Thread.start raising after NodeHistoryDB took its hold left the
    anchor held with _history=None, unreachable by stop()."""
    import daemon
    svc, order, made = _daemon_with_fakes(monkeypatch)

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(daemon.threading, "Thread", NoThread)
    svc.start()
    assert made, "history was never built"
    assert svc._history is None
    assert order[:1] == ["history.close"], "a failed start kept the anchor"
