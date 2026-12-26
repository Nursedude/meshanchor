"""Tests for utils._map_collector_meshcore_public."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

import pytest

msgpack = pytest.importorskip("msgpack")

from src.utils._map_source_gaps import MapSourceGapsMixin
from src.utils._map_collector_meshcore_public import (
    MeshCorePublicCollectorMixin,
)


class _Host(MapSourceGapsMixin, MeshCorePublicCollectorMixin):
    """Minimal host class for the mixin — provides what the mixin expects."""

    def __init__(self, cache_path: Path, settings: dict | None = None):
        self._cache_path = cache_path
        self._settings = settings or {}

    def _meshcore_public_cache_path(self) -> Path:
        return self._cache_path

    @staticmethod
    def _is_valid_coordinate(lat, lon) -> bool:
        try:
            return (
                lat is not None and lon is not None
                and -90 <= float(lat) <= 90
                and -180 <= float(lon) <= 180
                and not (float(lat) == 0 and float(lon) == 0)
            )
        except (TypeError, ValueError):
            return False

    def _make_feature(self, node_id, name, lat, lon, network="meshtastic",
                      is_online=False, last_heard=None, last_seen="",
                      **kwargs) -> dict:
        return {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {
                "id": node_id,
                "name": name,
                "network": network,
                "is_online": is_online,
                "last_heard": last_heard,
                "last_seen": last_seen,
            },
        }


SAMPLE_RECORDS = [
    {
        "pk": bytes.fromhex("aa" * 32),
        "n": "Lat",
        "t": 1,
        "la": msgpack.Timestamp(1777319154, 0),
        "lat": 21.3069,
        "lon": -157.8583,
        "p": {"freq": 910.525, "bw": 62.5, "sf": 7, "cr": 5},
    },
    {
        "pk": bytes.fromhex("bb" * 32),
        "n": "Sat",
        "t": 1,
        "la": msgpack.Timestamp(1777319000, 0),
        "lat": 19.4351,
        "lon": -155.2138,
        "p": {"freq": 910.525, "bw": 62.5, "sf": 7, "cr": 5},
    },
    # Invalid coords — should skip
    {"pk": bytes.fromhex("cc" * 32), "n": "Junk", "lat": 999, "lon": 999},
    # No coords
    {"pk": bytes.fromhex("dd" * 32), "n": "Pos-less"},
]


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(cache_path=tmp_path / "cache.msgpack")


class TestMeshCorePublicCollector:
    def test_disabled_returns_empty(self, host):
        host._settings = {"meshcore_public_enabled": False}
        assert host._collect_meshcore_public() == []

    def test_no_msgpack_returns_empty(self, host, monkeypatch):
        monkeypatch.setattr(
            "src.utils._map_collector_meshcore_public._HAS_MSGPACK", False,
        )
        assert host._collect_meshcore_public() == []

    def test_fetch_decodes_and_filters(self, host):
        raw = msgpack.packb(SAMPLE_RECORDS)
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen"
        ) as mock_open:
            # body then EOF — the fetch reads in bounded chunks until b"".
            mock_open.return_value.__enter__.return_value.read.side_effect = [raw, b""]
            features = host._collect_meshcore_public()
        # 2 valid, 2 skipped (one bad coords, one no coords)
        assert len(features) == 2
        ids = {f["properties"]["id"] for f in features}
        assert ids == {f"meshcore:{'aa'*32}", f"meshcore:{'bb'*32}"}
        first = features[0]
        assert first["properties"]["network"] == "meshcore"
        assert first["properties"]["source"] == "meshcore_public"
        assert first["properties"]["pubkey"] == "aa" * 32
        assert "radio_params" in first["properties"]
        assert first["properties"]["radio_params"]["freq"] == 910.525

    def test_cache_hit_skips_fetch(self, host, tmp_path):
        # Pre-populate cache file
        raw = msgpack.packb(SAMPLE_RECORDS)
        host._cache_path.parent.mkdir(parents=True, exist_ok=True)
        host._cache_path.write_bytes(raw)
        # Set TTL well in the future
        host._settings = {"meshcore_public_cache_ttl_sec": 99999}
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen"
        ) as mock_open:
            features = host._collect_meshcore_public()
            mock_open.assert_not_called()
        assert len(features) == 2

    def test_stale_cache_falls_back_when_fetch_fails(self, host, tmp_path):
        raw = msgpack.packb(SAMPLE_RECORDS)
        host._cache_path.parent.mkdir(parents=True, exist_ok=True)
        host._cache_path.write_bytes(raw)
        # Make cache stale (mtime in the past)
        old_mtime = time.time() - 10000
        import os as _os
        _os.utime(host._cache_path, (old_mtime, old_mtime))
        host._settings = {"meshcore_public_cache_ttl_sec": 60}
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen",
            side_effect=OSError("network down"),
        ):
            features = host._collect_meshcore_public()
        # Used stale cache rather than returning empty
        assert len(features) == 2

    def test_decode_error_returns_empty(self, host):
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen"
        ) as mock_open:
            mock_open.return_value.__enter__.return_value.read.side_effect = [
                b"not msgpack \xff\xff", b"",
            ]
            features = host._collect_meshcore_public()
        assert features == []

    def test_max_nodes_cap_enforced(self, host):
        big_records = SAMPLE_RECORDS * 100  # 400 records, 200 valid
        raw = msgpack.packb(big_records)
        host._settings = {"meshcore_public_max_nodes": 50}
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen"
        ) as mock_open:
            # body then EOF — the fetch reads in bounded chunks until b"".
            mock_open.return_value.__enter__.return_value.read.side_effect = [raw, b""]
            features = host._collect_meshcore_public()
        # Capped at 50 records iterated; some may be invalid → <= 50.
        # > 0 so an empty (failed) fetch cannot pass this vacuously.
        assert 0 < len(features) <= 50

    def test_fetch_failure_no_cache_returns_empty(self, host):
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen",
            side_effect=OSError("network down"),
        ):
            features = host._collect_meshcore_public()
        assert features == []

    def test_pk_as_string(self, host):
        records = [
            {"pk": "AABBCC", "n": "StrPk", "lat": 1.0, "lon": 2.0},
        ]
        raw = msgpack.packb(records)
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen"
        ) as mock_open:
            # body then EOF — the fetch reads in bounded chunks until b"".
            mock_open.return_value.__enter__.return_value.read.side_effect = [raw, b""]
            features = host._collect_meshcore_public()
        assert len(features) == 1
        assert features[0]["properties"]["pubkey"] == "aabbcc"


def _rec(tag: str, ts):
    return {"pk": bytes.fromhex(tag * 32), "n": tag, "lat": 21.3, "lon": -157.8,
            "la": msgpack.Timestamp(ts, 0) if ts is not None else None}


class TestCapKeepsFreshest:
    """2026-09-28: the upstream list is not ordered by recency (64,139 records;
    the cut tail was slightly FRESHER than the head), so cutting at index
    max_nodes dropped an arbitrary 22% — incl. 10 of Hawaii's 53 nodes."""

    def test_cap_keeps_most_recently_heard(self, host):
        stale = [_rec("0" + str(i), 1_000_000 + i) for i in range(5)]
        fresh = [_rec("a" + str(i), 1_777_000_000 + i) for i in range(3)]
        feats = host._meshcore_public_to_features(stale + fresh, max_nodes=3)
        assert {f["properties"]["name"] for f in feats} == {"a0", "a1", "a2"}

    def test_undated_records_go_last(self, host):
        recs = [_rec("0" + str(i), None) for i in range(3)] + [_rec("a1", 1_777_000_000)]
        feats = host._meshcore_public_to_features(recs, max_nodes=1)
        assert [f["properties"]["name"] for f in feats] == ["a1"]

    def test_cap_witness_says_kept_of_total(self, host):
        recs = [_rec("0" + str(i), 1_000_000 + i) for i in range(5)]
        host._meshcore_public_to_features(recs, max_nodes=2)
        assert host._meshcore_public_cap == {"kept": 2, "of": 5}

    def test_no_witness_when_under_cap(self, host):
        host._meshcore_public_to_features([_rec("01", 1_000_000)], max_nodes=5)
        assert host._meshcore_public_cap is None

    def test_witness_reset_when_source_disabled(self, host):
        host._meshcore_public_cap = {"kept": 1, "of": 9}
        host._settings = {"meshcore_public_enabled": False}
        host._collect_meshcore_public()
        assert host._meshcore_public_cap is None

    def test_source_summary_reports_the_cap(self):
        from src.utils.map_data_collector import MapDataCollector
        c = MapDataCollector(meshtastic_enabled=False, enable_history=False,
                             meshforge_maps_enabled=False)
        c._meshcore_public_cap = {"kept": 50000, "of": 64139}
        summary = c._get_source_summary([], [], [], meshcore_public=[{}] * 3)
        assert summary["meshcore_public_capped"] == {"kept": 50000, "of": 64139}
        c._meshcore_public_cap = None
        assert "meshcore_public_capped" not in c._get_source_summary([], [], [])


class _TrickleResponse:
    """A body that trickles STEADILY and never ends — each recv lands well inside
    urlopen's per-socket timeout, so that timeout never fires (MF 2026-06-26:
    map.meshcore.dev took 533 s on one read). Models HTTPResponse.read(n), which
    blocks until n bytes arrive, by advancing a FAKE monotonic clock at
    ``rate`` bytes/s — no real waiting, no network."""

    def __init__(self, clock: list, rate: int = 64 * 1024):
        self._clock = clock
        self._rate = rate

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            raise AssertionError("unbounded read() of a never-ending body")
        self._clock[0] += n / self._rate
        return b"\x00" * n

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestTotalReadDeadline:
    """MA-BREAD: the TOTAL fetch is bounded by a monotonic deadline, not only by
    urlopen's per-recv timeout (MF `3da5b40b`, never ported)."""

    @pytest.fixture
    def trickle(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        # 8 MB cap keeps the test small; at 64 KB/s the OLD single
        # read(cap + 1) costs 128 fake seconds, well past a 30 s deadline.
        monkeypatch.setattr(
            "src.utils._map_collector_meshcore_public.MAX_MESHCORE_PUBLIC_BYTES",
            8 * 1024 * 1024,
        )
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen",
            return_value=_TrickleResponse(clock),
        ):
            yield clock

    def test_trickling_source_is_cut_at_the_total_deadline(self, host, trickle):
        start = trickle[0]
        host._collect_meshcore_public()
        elapsed = trickle[0] - start
        # 30 s deadline + at most one in-flight chunk (256 KB at 64 KB/s = 4 s).
        assert elapsed <= 30 + 4, (
            f"fetch ran {elapsed:.0f} fake s — the total read is unbounded"
        )

    def test_deadline_serves_stale_cache(self, host, trickle):
        host._cache_path.write_bytes(msgpack.packb(SAMPLE_RECORDS))
        old = time.time() - 10000
        import os as _os
        _os.utime(host._cache_path, (old, old))
        host._settings = {"meshcore_public_cache_ttl_sec": 60}
        start = trickle[0]
        features = host._collect_meshcore_public()
        assert trickle[0] - start <= 30 + 4
        assert len(features) == 2  # stale cache, not empty

    # Fable r1 (2026-12-08) mutation survivors: the setting, the <= 0 guard
    # and the oversize reject were untested.
    def test_max_seconds_setting_is_honoured(self, host, trickle):
        host._settings = {"meshcore_public_max_seconds": 10}
        start = trickle[0]
        host._collect_meshcore_public()
        assert trickle[0] - start <= 10 + 4

    @pytest.mark.parametrize("bad", [0, -5, "abc", float("inf"), None])
    def test_unusable_max_seconds_falls_back_never_raises(self, host, trickle, bad):
        host._settings = {"meshcore_public_max_seconds": bad}
        start = trickle[0]
        assert host._collect_meshcore_public() == []  # no cache, no raise
        assert trickle[0] - start <= 30 + 4

    def test_oversize_body_rejected_and_not_cached(self, host, monkeypatch):
        # 8 MB cap is an exact multiple of the 256 KB read chunk: a cap of
        # MAX (not MAX + 1) would truncate at exactly MAX, pass the size
        # check, and cache a truncated body.
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(
            "src.utils._map_collector_meshcore_public.MAX_MESHCORE_PUBLIC_BYTES",
            8 * 1024 * 1024,
        )
        fast = _TrickleResponse(clock, rate=1024 ** 3)  # ~instant, never EOF
        with patch(
            "src.utils._map_collector_meshcore_public.urllib.request.urlopen",
            return_value=fast,
        ):
            assert host._collect_meshcore_public() == []
        assert not host._cache_path.exists()
