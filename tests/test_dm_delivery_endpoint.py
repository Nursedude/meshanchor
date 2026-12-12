"""BIC-2 MA slice 1b — GET /api/gateway/dm_delivery (seam 3).

The map daemon serves the reply rows the gateway wrote. A store it cannot
read is a 500 with a reason — never an empty list, which would read as
"no replies were sent".
"""
from unittest.mock import patch

import pytest

from gateway.dm_delivery import DmDeliveryStore
from tests.test_gateway_endpoints import _handler, _read_body


@pytest.fixture
def store(tmp_path, monkeypatch):
    db = tmp_path / "counters.db"
    monkeypatch.setenv("MESHANCHOR_DELIVERY_COUNTERS_DB", str(db))
    return DmDeliveryStore(db_path=db)


def _get(path="/api/gateway/dm_delivery"):
    h = _handler(path)
    h.do_GET()
    return h, _read_body(h)


class TestDmDeliveryEndpoint:
    def test_serves_rows_newest_first_with_status_counts(self, store):
        a = store.open("p3", "moc3", window_s=6.0, ts=1000.0)
        store.close(a, "delivered", elapsed_s=0.5, ts=1000.5)
        store.record("nobody", "moc3", "no_contact", ts=1001.0)
        h, body = _get()
        h.send_response.assert_called_with(200)
        assert [r["status"] for r in body["rows"]] == ["no_contact", "delivered"]
        assert body["counts"] == {"no_contact": 1, "delivered": 1}
        assert body["grace_s"] > 0 and "generated_ts" in body

    def test_trailing_slash_is_the_same_route(self, store):
        store.record("p3", "o", "refused", ts=1.0)
        h, body = _get("/api/gateway/dm_delivery/")
        h.send_response.assert_called_with(200)
        assert len(body["rows"]) == 1

    def test_no_replies_yet_is_an_empty_list_with_200(self, store):
        h, body = _get()
        h.send_response.assert_called_with(200)
        assert body["rows"] == [] and body["counts"] == {}

    def test_unreadable_store_is_500_never_an_empty_list(self, store):
        with patch("gateway.dm_delivery.DmDeliveryStore.recent",
                   side_effect=OSError("disk I/O error")):
            h, body = _get()
        h.send_response.assert_called_with(500)
        assert body["error"] == "dm_delivery_unavailable"
        assert "disk I/O error" in body["reason"]
        assert "rows" not in body


class TestReviewR1OnlyTrustedCallersReadWhoMessagedWhom:
    def test_untrusted_caller_gets_403_and_no_rows(self, store):
        store.record("p3", "moc3", "refused", ts=1.0)
        h = _handler("/api/gateway/dm_delivery")
        h.client_address = ("203.0.113.5", 50000)    # TEST-NET-3, not LAN
        h.do_GET()
        h.send_response.assert_called_with(403)
        assert "rows" not in _read_body(h)


class TestR2NoWriterIsNotNoReplies:
    def test_missing_store_is_no_writer_without_rows_and_creates_nothing(
            self, tmp_path, monkeypatch):
        db = tmp_path / "fresh" / "counters.db"
        monkeypatch.setenv("MESHANCHOR_DELIVERY_COUNTERS_DB", str(db))
        h, body = _get()
        h.send_response.assert_called_with(200)
        assert body["state"] == "no_writer" and "rows" not in body
        assert not db.exists()

    def test_serves_the_whole_ring_not_a_page(self, store):
        # m12
        for i in range(60):
            store.record(f"c{i}", "o", "refused", ts=float(i))
        _h, body = _get()
        assert len(body["rows"]) == 60 and body["state"] == "ok"
