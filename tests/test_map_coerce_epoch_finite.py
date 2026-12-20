"""The map's stamp parser obeys THE one finite-number rule (hfm #5/#6).

`MapCollectorConfigMixin._coerce_epoch` hand-copied half of
`utils.finite_stamp.finite` (bool, 10**400) and missed `isfinite`: NaN, ±inf
and the strings "nan" / "inf" / "1e999" came back as NaN / ±inf. Measured
2026-12-18: `json.dumps({"last_heard": nan})` → `{"last_heard": NaN}` —
not JSON; a browser's JSON.parse rejects the WHOLE payload, so one forged or
corrupt node stamp could blank the map, not just one node. (MeshAnchor's
diverged twin also RAISED on 10**400, breaking its NEVER-raises contract.)

The END pinned here is each consumer that COERCES a cached stamp:
`_load_rns_position_cache` (both repos — `json.load` accepts the `NaN` /
`1e999` literals in the operator-owned cache file). MeshAnchor's
`_node_cache_to_feature` does not coerce (and does not carry `last_heard`
at all — PRE-EXISTING; MeshForge fixed that 11-08), so it is not pinned
here. It must yield JSON that serializes under
`allow_nan=False`, the stamp read as unknown (0).

CLOSED 2026-12-19 by the serving-seam port (MeshForge 187cb752) —
`tests/test_map_serving_seam_finite.py`: the SERVE layer (`utils.strict_json`,
AST-guarded in every response/frame-writing module) nulls any non-finite
float in any field; the SOURCE layer scrubs inside `_make_feature` (which the
meshcore_public `last_advert` path below goes through) and the three
meshtastic `lastHeard` parsers zero a non-finite stamp instead of raising.
The open list as it stood (Fable r1 12-18, IMP-3) — paths that JUDGE a stamp
through `_is_node_online` (coerced) and then STORE the RAW value as
`last_heard` (MeshAnchor names — MeshForge's twin of this file lists its own):
  - `_parse_tcp_node` and `_extract_node_info_without_position`
    (`_map_collector_meshtastic.py`; `lastHeard` NaN → ValueError, ±inf →
    OverflowError from `int(now - last_heard)`)
  - `_map_collector_meshcore_public.py` ~line 303 (`last_advert` → raw
    `last_heard`; by reading, not probed)
  - `_make_feature` copies a raw `last_seen`, and the map's `json.dumps`
    serving sites emit NaN for ANY non-finite field (snr, rssi, battery,
    sensors).
NON-EXHAUSTIVE — re-derive by grep for every `last_heard`/`last_seen` store at
that slice's start. MeshForge's twin carries strict xfails for the raw
`last_seen` leg; this file has none (MeshAnchor's `_node_cache_to_feature`
never coerces).
"""
import json
import math
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from utils._map_collector_config import MapCollectorConfigMixin as M  # noqa: E402

NON_FINITE = [float("nan"), float("inf"), float("-inf"),
              "nan", "NaN", "inf", "-inf", "Infinity", "1e999", " nan ",
              10 ** 400]


@pytest.mark.parametrize("v", NON_FINITE, ids=repr)
def test_non_finite_stamp_is_unknown(v):
    assert M._coerce_epoch(v) == 0.0


@pytest.mark.parametrize("v,want", [
    (1700000000, 1700000000.0),
    (1700000000.5, 1700000000.5),
    ("1700000000", 1700000000.0),
    ("2026-12-18T10:00:00Z", 1797588000.0),
    ("2026-12-18T10:00:00+00:00", 1797588000.0),
    (None, 0.0), (True, 0.0), ("", 0.0), ("garbage", 0.0), ([], 0.0),
])
def test_finite_and_junk_unchanged(v, want):
    assert M._coerce_epoch(v) == want


def test_every_result_is_finite_for_a_hostile_vocabulary():
    vocab = NON_FINITE + [1e308, -1e308, "1e308", "-1e308", 0, -5, "0",
                          "9999-12-31T23:59:59Z", "0001-01-01T00:00:00Z",
                          {"x": 1}, b"123", object()]
    for v in vocab:
        r = M._coerce_epoch(v)
        assert isinstance(r, float) and math.isfinite(r), (v, r)


def _paths_class():
    import utils.paths as p
    return getattr(p, "MeshForgePaths", None) or getattr(p, "MeshAnchorPaths")


@pytest.fixture
def collector(tmp_path, monkeypatch):
    # Pin ambient state: the RNS cache AND the operator home (the second
    # source, node_cache.json) both resolve under tmp. (MeshAnchor's
    # MapDataCollector has no config_dir: construction still READS
    # $HOME/.config/meshanchor/map_settings.json — verdict-independent,
    # Fable r2 drilled a hostile file there: still 34 passed, file unchanged.)
    import utils._map_collector_rns as rns_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(rns_mod, "get_real_user_home", lambda: home)
    from utils.map_data_collector import MapDataCollector
    try:
        return MapDataCollector(cache_dir=tmp_path, config_dir=tmp_path,
                                enable_history=False)
    except TypeError:                       # MeshAnchor: no config_dir
        return MapDataCollector(cache_dir=tmp_path, enable_history=False)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999",
                                     '"nan"', '"inf"'])
@pytest.mark.parametrize("field", ["last_heard", "last_seen"])
def test_rns_position_cache_with_a_non_finite_stamp_is_valid_json(
        collector, tmp_path, monkeypatch, literal, field):
    cache = tmp_path / "rns_nodes.json"
    cache.write_text('{"nodes": [{"id": "rns_0123456789abcdef", '
                     '"latitude": 19.7, "longitude": -155.08, '
                     f'"name": "probe", "{field}": {literal}}}]}}')
    monkeypatch.setattr(_paths_class(), "rns_nodes_cache_path",
                        classmethod(lambda cls: cache))
    positions = collector._load_rns_position_cache()
    assert "0123456789abcdef" in positions, "a bad stamp must not drop the node"
    json.dumps(positions, allow_nan=False)  # raises ValueError on NaN/inf
    assert positions["0123456789abcdef"]["last_heard"] == 0.0
