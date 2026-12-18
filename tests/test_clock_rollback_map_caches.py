"""A cache file whose mtime is AHEAD of the clock is a clock artifact, never
"fresh" (hfm #6). MeshForge port (12-18, MF stamp_age arc).

RTC-less Pis forge wall-clock: after a power cut the clock can come back
BEHIND a file's mtime until NTP steps. ``now - mtime`` is then negative and
``age < max_age`` served the MQTT / node_cache / rns caches as fresh. The
lower bound is ``utils.stamp_age.FUTURE_SLOP_S`` (byte-identical to MF's).
"""
import json
import logging
import os
import time
from unittest.mock import patch

import pytest

from utils import map_data_collector as mdc


def _collector(tmp_path):
    with patch.object(mdc, "get_real_user_home", return_value=tmp_path / "home"):
        return mdc.MapDataCollector(cache_dir=tmp_path / "cache",
                                    enable_history=False)


def _touch(p, ahead_s):
    m = time.time() + ahead_s
    os.utime(p, (m, m))


@pytest.mark.parametrize("ahead,served", [(3000, False), (60, True),
                                          (-10, True), (-3600, False)])
def test_mqtt_cache_window(tmp_path, ahead, served):
    c = _collector(tmp_path)
    c._cache_dir.mkdir(parents=True, exist_ok=True)
    p = c._cache_dir / "mqtt_nodes.json"
    p.write_text(json.dumps({"type": "FeatureCollection",
                             "features": [{"id": "!a"}]}))
    _touch(p, ahead)
    with patch.object(mdc, "get_local_subscriber", side_effect=RuntimeError):
        got = c._collect_mqtt()
    assert (got == [{"id": "!a"}]) is served


def _node(lat=19.5):
    return {"id": "!a", "name": "a", "last_seen": time.time() - 5,
            "latitude": lat, "longitude": -155.5}


@pytest.mark.parametrize("future", [True, False])
def test_node_cache_gate_refuses_a_future_mtime(tmp_path, future):
    home = tmp_path / "home"
    p = home / ".config" / "meshanchor" / "node_cache.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"nodes": [_node()]}))
    _touch(p, 3000 if future else -10)
    absent_rns = tmp_path / "no_rns.json"
    with patch.object(mdc, "get_real_user_home", return_value=home), \
         patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path",
               return_value=absent_rns):
        c = mdc.MapDataCollector(cache_dir=tmp_path / "cache",
                                 enable_history=False)
        feats = c._collect_node_tracker()
    assert (feats == []) is future


@pytest.mark.parametrize("future", [True, False])
def test_rns_cache_gate_refuses_a_future_mtime(tmp_path, future):
    home = tmp_path / "home"
    home.mkdir()
    rns = tmp_path / "rns_nodes.json"
    rns.write_text(json.dumps({"nodes": [_node()]}))
    _touch(rns, 3000 if future else -10)
    with patch.object(mdc, "get_real_user_home", return_value=home), \
         patch("utils.paths.MeshAnchorPaths.rns_nodes_cache_path",
               return_value=rns):
        c = mdc.MapDataCollector(cache_dir=tmp_path / "cache",
                                 enable_history=False)
        feats = c._collect_node_tracker()
    assert (feats == []) is future


def test_future_mtime_warns_once_per_episode(tmp_path, caplog):
    p = tmp_path / "x.json"
    mdc._FUTURE_WARNED.discard(str(p))
    with caplog.at_level(logging.WARNING, logger=mdc.__name__):
        assert mdc._future_mtime(p, -3000) is True
        assert mdc._future_mtime(p, -3000) is True
        assert mdc._future_mtime(p, -60) is False
        assert mdc._future_mtime(p, -3000) is True
    assert sum("in the future" in r.getMessage() for r in caplog.records) == 2


def test_future_warning_is_capped(tmp_path, caplog):
    """A finite but absurd mtime gap prints the ONE bound
    (stamp_age.fmt_secs), never ~300 digits."""
    p = tmp_path / "y.json"
    mdc._FUTURE_WARNED.discard(str(p))
    with caplog.at_level(logging.WARNING, logger=mdc.__name__):
        assert mdc._future_mtime(p, -1e300) is True
    msg = caplog.records[-1].getMessage()
    assert ">10000000000s" in msg and len(msg) < 300


def test_stamp_age_is_byte_identical_to_meshforge():
    """Pinned from both sides (hfm #5): here, and MeshForge's
    scripts/parity_check.py BYTE_IDENTICAL (12-18)."""
    from pathlib import Path
    mf = Path("/opt/meshforge/src/utils/stamp_age.py")
    if not mf.exists():
        pytest.skip("MeshForge checkout not on this box")
    ma = Path(__file__).resolve().parents[1] / "src" / "utils" / "stamp_age.py"
    assert ma.read_bytes() == mf.read_bytes()
