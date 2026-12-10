"""Directory refresh throttle for EXTERNAL-bulk rows (SD-write fix, 2026-12-09).

MEASURED on meshanchor-server (/proc/<pid>/io): the map service wrote
17.6 GB/day. The `nodes` directory UPSERT re-stamped all ~50k
meshcore_public rows every ~5 min collect (~13 MB of WAL+checkpoint per
cycle, measured on a 50k-row copy) although the public payload itself only
refreshes hourly. An external-bulk re-sighting of an unchanged-age row now
refreshes at most once per DIRECTORY_EXTERNAL_REFRESH_S; local origins
always write; the skip is counted (honest_failure_modes #9).
"""

from pathlib import Path

import pytest

from utils import node_history as nh
from utils.node_history import NodeHistoryDB

T0 = 1_800_000_000.0
W = nh.DIRECTORY_EXTERNAL_REFRESH_S


@pytest.fixture
def hist(tmp_path: Path) -> NodeHistoryDB:
    return NodeHistoryDB(db_path=tmp_path / "node_history.db",
                         retention_seconds=86400)


def _feat(nid, origin="meshcore_public", lat=19.4, lon=-155.0, name="n"):
    return {"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"id": nid, "network": "meshcore", "name": name,
                           "source_origin": origin}}


def _row(hist, nid):
    conn = hist._connect()
    try:
        return conn.execute(
            "SELECT last_seen, obs_count, source_origin, last_lat FROM nodes "
            "WHERE node_id = ?", (nid,)).fetchone()
    finally:
        conn.close()


def test_window_covers_a_collect_cycle_and_not_retention():
    assert 300 < W <= 3600
    assert W < nh.DEFAULT_DIRECTORY_RETENTION_EXTERNAL


def test_external_resighting_inside_window_does_not_rewrite(hist):
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_feat("a")], T0 + 300)
    assert _row(hist, "a")[:2] == (T0, 1)


def test_external_resighting_after_window_refreshes(hist):
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_feat("a")], T0 + W)
    assert _row(hist, "a")[:2] == (T0 + W, 2)


def test_new_external_row_is_always_inserted(hist):
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_feat("a"), _feat("b")], T0 + 300)
    assert _row(hist, "b")[:2] == (T0 + 300, 1)


def test_local_origin_always_writes(hist):
    hist._apply_features_to_directory([_feat("a", origin="local_radio")], T0)
    hist._apply_features_to_directory([_feat("a", origin="local_radio")], T0 + 300)
    assert _row(hist, "a")[:2] == (T0 + 300, 2)


def test_local_sighting_of_a_public_row_promotes_inside_window(hist):
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_feat("a", origin="local_radio")], T0 + 300)
    last_seen, obs, origin, _lat = _row(hist, "a")
    assert (last_seen, obs, origin) == (T0 + 300, 2, "local_radio")


def test_clock_stepped_backward_resyncs_instead_of_freezing(hist):
    # RTC-less Pi: a row stamped in the "future" must not be frozen until the
    # clock catches up past it + W (honest_failure_modes #6).
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_feat("a")], T0 - 86400)
    assert _row(hist, "a")[0] == T0 - 86400


def test_skips_are_counted_and_surface_in_directory_stats(hist):
    hist._apply_features_to_directory([_feat("a"), _feat("b")], T0)
    assert hist.get_directory_stats()["external_refresh_skipped"] == 0
    hist._apply_features_to_directory(
        [_feat("a"), _feat("b"), _feat("c", origin="local_radio")], T0 + 300)
    assert hist.get_directory_stats()["external_refresh_skipped"] == 2


def test_return_counts_rows_actually_written(hist):
    hist._apply_features_to_directory([_feat("a"), _feat("b")], T0)
    assert hist._apply_features_to_directory([_feat("a"), _feat("b")], T0 + 300) == 0


# ── review r1 #2: the throttle skips RE-STAMPS, never content ──────────────

def _nopos(nid, **kw):
    f = _feat(nid, **kw)
    f["geometry"] = {}
    return f


def test_new_position_inside_window_lands(hist):
    hist._apply_features_to_directory([_nopos("a")], T0)
    hist._apply_features_to_directory([_feat("a", lat=20.5)], T0 + 300)
    last_seen, obs, _o, lat = _row(hist, "a")
    assert (last_seen, obs, lat) == (T0 + 300, 2, 20.5)


def test_moved_position_inside_window_lands(hist):
    hist._apply_features_to_directory([_feat("a", lat=19.4)], T0)
    hist._apply_features_to_directory([_feat("a", lat=19.9)], T0 + 300)
    assert _row(hist, "a")[3] == 19.9


def test_rename_inside_window_lands(hist):
    hist._apply_features_to_directory([_feat("a", name="old")], T0)
    hist._apply_features_to_directory([_feat("a", name="new")], T0 + 300)
    conn = hist._connect()
    try:
        name = conn.execute("SELECT name FROM nodes WHERE node_id='a'").fetchone()[0]
    finally:
        conn.close()
    assert name == "new"


def test_a_positionless_resighting_is_not_a_change(hist):
    # COALESCE keeps the known fix: a NULL position is "no news", not a change.
    hist._apply_features_to_directory([_feat("a")], T0)
    hist._apply_features_to_directory([_nopos("a")], T0 + 300)
    assert _row(hist, "a")[:2] == (T0, 1)
