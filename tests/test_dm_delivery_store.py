"""BIC-2 MA slice 1b — the persistent DM-reply outcome store (seam 1).

Every bridged "@contact" reply DM gets ONE row: opened when it goes out,
closed with its outcome. The reader labels a row with no outcome past its
window + grace as UNKNOWN — never as delivered, never as failed.
"""
import pytest

from gateway.dm_delivery import DmDeliveryStore, GRACE_S


@pytest.fixture
def store(tmp_path):
    return DmDeliveryStore(db_path=tmp_path / "delivery_counters.db")


def _only(rows):
    assert len(rows) == 1, rows
    return rows[0]


class TestWatchedReply:
    def test_open_reply_reads_waiting_inside_its_window(self, store):
        store.open("Base Uno", "moc3", window_s=6.0, ts=1000.0)
        row = _only(store.recent(now=1003.0))
        assert row["status"] == "waiting"
        assert row["contact"] == "Base Uno"
        assert row["origin"] == "moc3"

    def test_closed_reply_reads_its_outcome(self, store):
        rid = store.open("Base Uno", "moc3", window_s=6.0, ts=1000.0)
        store.close(rid, "delivered", elapsed_s=0.5, ts=1000.5)
        row = _only(store.recent(now=2000.0))
        assert row["status"] == "delivered"
        assert row["elapsed_s"] == 0.5


class TestUnknownIsFirstClass:
    def test_open_row_past_window_plus_grace_reads_unknown(self, store):
        # the bridge stopped / crashed before the watch closed
        store.open("Base Uno", "moc3", window_s=6.0, ts=1000.0)
        assert _only(store.recent(now=1000.0 + 6.0 + GRACE_S - 0.1))[
            "status"] == "waiting"
        assert _only(store.recent(now=1000.0 + 6.0 + GRACE_S + 0.1))[
            "status"] == "unknown"

    def test_late_ack_overwrites_no_receipt(self, store):
        rid = store.open("Base Uno", "moc3", window_s=6.0, ts=1000.0)
        store.close(rid, "no_receipt", elapsed_s=6.0, ts=1006.0)
        store.close(rid, "late", elapsed_s=9.0, ts=1009.0)
        row = _only(store.recent(now=2000.0))
        assert row["status"] == "late"
        assert row["elapsed_s"] == 9.0


class TestTerminalAtSend:
    @pytest.mark.parametrize("outcome", ["refused", "no_contact", "unwatchable"])
    def test_outcome_known_at_send_is_one_closed_row(self, store, outcome):
        store.record("Base Uno", "moc3", outcome, reason="r", ts=1000.0)
        row = _only(store.recent(now=99999.0))
        assert row["status"] == outcome
        assert row["reason"] == "r"


class TestValidation:
    def test_unknown_outcome_word_is_refused_loudly(self, store):
        rid = store.open("a", "b", window_s=6.0, ts=1.0)
        with pytest.raises(ValueError):
            store.close(rid, "failed")
        with pytest.raises(ValueError):
            store.record("a", "b", "waiting")


class TestRing:
    def test_ring_keeps_newest_rows(self, tmp_path):
        s = DmDeliveryStore(db_path=tmp_path / "d.db", ring_cap=3)
        for i in range(5):
            s.record(f"c{i}", "o", "refused", ts=float(i))
        assert [r["contact"] for r in s.recent(now=10.0)] == ["c4", "c3", "c2"]


class TestReviewR1NeverStallsTheRadioLoop:
    def test_a_locked_db_fails_fast_not_after_30s(self, store, tmp_path):
        # r1 I2: the store is written from the radio's asyncio loop
        import sqlite3
        import time as _t
        from gateway.dm_delivery import WRITE_BUSY_TIMEOUT_S
        rid = store.open("p3", "moc3", window_s=6.0, ts=1.0)
        holder = sqlite3.connect(tmp_path / "delivery_counters.db")
        holder.execute("BEGIN IMMEDIATE")
        try:
            t0 = _t.monotonic()
            with pytest.raises(sqlite3.OperationalError):
                store.close(rid, "delivered", elapsed_s=0.5)
            assert _t.monotonic() - t0 < WRITE_BUSY_TIMEOUT_S + 1.0
            assert WRITE_BUSY_TIMEOUT_S <= 1.0
        finally:
            holder.rollback()
            holder.close()


# ── review r2 folds ──

from gateway.dm_delivery import (QUEUED_MAX_S, StoreNotInitialised,  # noqa: E402
                                 printable)


class TestR2AcceptedRows:
    def test_accepted_row_reads_queued_then_unknown(self, store):
        # m05: an open row that never aired cannot read "queued" forever
        store.accept("p3", "moc3", ts=1000.0)
        assert _only(store.recent(now=1000.0 + QUEUED_MAX_S))["status"] == "queued"
        assert _only(store.recent(now=1000.0 + QUEUED_MAX_S + 1))[
            "status"] == "unknown"

    def test_aired_row_uses_its_own_air_time(self, store):
        rid = store.accept("p3", "moc3", ts=1000.0)
        store.aired(rid, window_s=6.0, ts=1050.0)
        assert _only(store.recent(now=1050.0 + 6 + GRACE_S - 1))[
            "status"] == "waiting"

    def test_closing_a_row_that_is_gone_is_loud(self, store):
        # r2 N5
        with pytest.raises(LookupError):
            store.close(999, "delivered")

    def test_record_stamps_its_outcome_time(self, store):
        # m26
        store.record("p3", "o", "refused", ts=5.0)
        assert _only(store.recent(now=6.0))["ts_outcome"] == 5.0


class TestR2PrintableNames:
    def test_controls_and_surrogates_never_reach_the_store(self, store):
        # r2 I1 / N6: NUL, ESC, a lone surrogate
        store.record("a\x00b\x1b[2J", "ch\ud800x", "no_contact", ts=1.0)
        row = _only(store.recent(now=2.0))
        assert row["contact"] == "a?b?[2J" and row["origin"] == "ch?x"

    def test_printable_caps_length(self):
        assert printable("x" * 500, 64) == "x" * 64


class TestR2TheReaderCreatesNothing:
    def test_missing_file_is_not_initialised_and_stays_missing(self, tmp_path):
        db = tmp_path / "nope" / "delivery_counters.db"
        r = DmDeliveryStore(db_path=db, writer=False)
        with pytest.raises(StoreNotInitialised):
            r.recent()
        assert not db.exists() and not db.parent.exists()

    def test_gateway_db_without_reply_tables_is_not_touched(self, tmp_path):
        import sqlite3
        db = tmp_path / "delivery_counters.db"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE events (ts REAL)")
        c.commit()
        c.close()
        r = DmDeliveryStore(db_path=db, writer=False)
        with pytest.raises(StoreNotInitialised):
            r.writer_started_ts()
        c = sqlite3.connect(db)
        names = {n for (n,) in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        c.close()
        assert names == {"events"}

    def test_reader_cannot_write(self, store, tmp_path):
        r = DmDeliveryStore(db_path=tmp_path / "delivery_counters.db",
                            writer=False)
        with pytest.raises(PermissionError):
            r.record("a", "b", "refused")

    def test_writer_mark_is_readable(self, store, tmp_path):
        r = DmDeliveryStore(db_path=tmp_path / "delivery_counters.db",
                            writer=False)
        assert r.writer_started_ts() > 0


class TestR3Pins:
    def test_tables_without_the_writer_mark_are_not_initialised(
            self, store, tmp_path):
        # m15
        import sqlite3
        db = tmp_path / "delivery_counters.db"
        c = sqlite3.connect(db)
        c.execute("DELETE FROM dm_meta")
        c.commit()
        c.close()
        r = DmDeliveryStore(db_path=db, writer=False)
        with pytest.raises(StoreNotInitialised):
            r.writer_started_ts()

    def test_close_sanitises_the_reason(self, store):
        # m36
        rid = store.accept("p3", "o", ts=1.0)
        store.close(rid, "refused", reason="a\x1bb\x00c")
        # r5: control chars make it free text → refused at the boundary
        assert _only(store.recent(now=2.0))["reason"] == "unrecordable reason"


def test_reopening_the_writer_restamps_its_mark(tmp_path):
    # m39: "when a MeshCore writer LAST opened the store"
    db = tmp_path / "d.db"
    DmDeliveryStore(db_path=db)
    r = DmDeliveryStore(db_path=db, writer=False)
    first = r.writer_started_ts()
    import time as _t
    _t.sleep(0.01)
    DmDeliveryStore(db_path=db)
    assert r.writer_started_ts() > first


class TestR5StoreRefusesFreeText:
    @pytest.mark.parametrize("reason", [
        "write failed: could not send b'x'", 'he said "hi"', "a(b)", "x" * 61,
        "line\nbreak"])
    def test_a_reason_that_is_not_a_plain_word_is_not_stored(self, store,
                                                             reason):
        store.record("p3", "o", "send_error", reason=reason, ts=1.0)
        assert _only(store.recent(now=2.0))["reason"] == "unrecordable reason"

    @pytest.mark.parametrize("reason", [
        "TimeoutError", "tx_guard error RuntimeError", "not connected",
        "ERR_CODE_TABLE_FULL", "no expected_ack in the send result",
        "send queue full", "companion error"])
    def test_our_own_words_are_kept(self, store, reason):
        rid = store.accept("p3", "o", ts=1.0)
        store.close(rid, "send_error", reason=reason)
        assert _only(store.recent(now=2.0))["reason"] == reason


# ── BIC-2 MA 1c (Q7): the row keeps the QUERY and records whom it resolved to


class TestR1cResolvedContact:
    def test_accepted_row_records_its_resolution(self, store):
        rid = store.accept("base", "moc3", ts=1.0)
        store.resolved(rid, "Base Uno", "aabbccdd")
        row = _only(store.recent(now=2.0))
        assert (row["contact"], row["resolved_name"], row["resolved_pk"]) == (
            "base", "Base Uno", "aabbccdd")

    def test_an_unresolved_row_reads_none_its_outcome_says_why(self, store):
        # review r1 #1: "" would overlap a real (nameless) resolution
        store.record("nobody", "moc3", "no_contact", ts=1.0)
        row = _only(store.recent(now=2.0))
        assert (row["resolved_name"], row["resolved_pk"]) == (None, None)

    def test_an_accepted_row_is_unresolved_until_resolved(self, store):
        store.accept("q", "o", ts=1.0)
        row = _only(store.recent(now=2.0))
        assert (row["resolved_name"], row["resolved_pk"]) == (None, None)

    def test_a_nameless_contact_resolves_to_empty_name_not_none(self, store):
        rid = store.accept("7eb0fa", "o", ts=1.0)
        store.resolved(rid, "", "7eb0fa28")
        row = _only(store.recent(now=2.0))
        assert (row["resolved_name"], row["resolved_pk"]) == ("", "7eb0fa28")

    def test_fallback_rows_carry_the_resolution_too(self, store):
        store.open("base", "moc3", window_s=6.0, ts=1.0,
                   resolved_name="Base Uno", resolved_pk="aabbccdd")
        store.record("p", "moc3", "refused", ts=2.0,
                     resolved_name="p4", resolved_pk="7eb0fa28")
        assert [(r["resolved_name"], r["resolved_pk"])
                for r in store.recent(now=3.0)] == [
            ("p4", "7eb0fa28"), ("Base Uno", "aabbccdd")]

    def test_resolution_is_sanitised(self, store):
        rid = store.accept("q", "o", ts=1.0)
        store.resolved(rid, "a\x00b\x1b[2J" + "z" * 100, "AABBCCDD-not-hex")
        row = _only(store.recent(now=2.0))
        assert "\x00" not in row["resolved_name"] and "\x1b" not in row["resolved_name"]
        assert len(row["resolved_name"]) <= 64
        assert row["resolved_pk"] == ""     # unusable key: resolved, key unknown

    def test_resolving_a_gone_row_is_loud(self, store):
        with pytest.raises(LookupError):
            store.resolved(999, "x", "aabbccdd")

    def test_ambiguous_is_a_terminal_outcome(self, store):
        store.record("base", "moc3", "ambiguous", ts=1.0)
        assert _only(store.recent(now=2.0))["status"] == "ambiguous"


class TestR1cSchemaUpgrade:
    """meshanchor-server's store predates 1c: the writer adds the columns;
    a reader on the old table never crashes, and says 'not recorded'."""

    OLD = ("CREATE TABLE dm_outcomes (id INTEGER PRIMARY KEY AUTOINCREMENT,"
           " ts_accepted REAL NOT NULL, ts_aired REAL,"
           " contact TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',"
           " window_s REAL, outcome TEXT, reason TEXT NOT NULL DEFAULT '',"
           " elapsed_s REAL, ts_outcome REAL)")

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

    def test_reader_on_the_old_table_reads_none(self, tmp_path):
        db = self._old_db(tmp_path)
        row = _only(DmDeliveryStore(db_path=db, writer=False).recent(now=2.0))
        assert row["status"] == "delivered"
        assert (row["resolved_name"], row["resolved_pk"]) == (None, None)

    def test_writer_upgrades_in_place_and_keeps_old_rows(self, tmp_path):
        db = self._old_db(tmp_path)
        w = DmDeliveryStore(db_path=db)
        rid = w.accept("base", "moc3", ts=3.0)
        w.resolved(rid, "Base Uno", "aabbccdd")
        rows = w.recent(now=4.0)
        # review r1 #1: the pre-1c row reads None ("not recorded"), never ""
        assert [(r["contact"], r["resolved_name"], r["resolved_pk"])
                for r in rows] == [("base", "Base Uno", "aabbccdd"),
                                   ("p4", None, None)]
        DmDeliveryStore(db_path=db)               # idempotent
