"""device_config_store never overwrites a store it could not read.

Data-loss bug (Fable MA-port r2, 2026-12-07; MeshForge twin fixed in
31016d35): ``load_device_config`` maps a missing file AND every read/parse
error to ``{}``, and ``save_device_setting(s)`` read-modify-wrote over that
``{}`` — so one save against a damaged or unreadable ``device_config.yaml``
wiped every saved lora/owner/mqtt setting and reported success.
The save path now reads tri-state (present / absent / unreadable) and
REFUSES on unreadable, leaving the file byte-identical (hfm #1/#2).
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from utils import device_config_store as dcs

DAMAGE = {
    "unparseable": "lora:\n  modem_preset: LONG_FAST\nmqtt: [unclosed\n",
    "list-topped": "- a\n- b\n",
}


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "device_config.yaml"
    with patch("utils.device_config_store._get_config_path", return_value=path), \
            patch("utils.device_config_store._fix_file_ownership"):
        yield path


def _save(how):
    if how == "one":
        return dcs.save_device_setting("mqtt", "address", "m")
    return dcs.save_device_settings({"mqtt": {"address": "m"}})


@pytest.mark.parametrize("damage", sorted(DAMAGE), ids=sorted(DAMAGE))
@pytest.mark.parametrize("how", ["one", "many"])
def test_a_save_never_overwrites_a_damaged_store(store, how, damage):
    store.write_text(DAMAGE[damage])
    before = store.read_bytes()
    assert _save(how) is False
    assert store.read_bytes() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
@pytest.mark.parametrize("how", ["one", "many"])
def test_a_save_never_overwrites_an_unreadable_store(store, how):
    """A file the process may not read is UNKNOWN content, not 'nothing
    stored' — the atomic rename would replace it in a writable dir."""
    store.write_text("owner:\n  long_name: keep-me\n")
    store.chmod(0)
    try:
        assert _save(how) is False
        store.chmod(0o600)
        assert "keep-me" in store.read_text()
    finally:
        store.chmod(0o600)


@pytest.mark.parametrize("how", ["one", "many"])
def test_a_save_merges_into_a_healthy_store(store, how):
    store.write_text(dcs.DEVICE_CONFIG_HEADER + "owner:\n  long_name: keep-me\n")
    assert _save(how) is True
    assert dcs.load_device_config() == {"owner": {"long_name": "keep-me"},
                                        "mqtt": {"address": "m"}}


@pytest.mark.parametrize("how", ["one", "many"])
def test_absent_and_empty_stores_are_first_writes(store, how):
    assert _save(how) is True                       # absent → created
    store.write_text("")                            # empty → yaml None → {}
    assert _save(how) is True
    assert dcs.load_device_config() == {"mqtt": {"address": "m"}}


def test_strict_reader_names_the_damage(store):
    store.write_text(DAMAGE["list-topped"])
    with pytest.raises(dcs.DeviceConfigUnreadable, match="not a mapping"):
        dcs._load_strict()


def _py314_exists(self, *, follow_symlinks=True):
    """Python 3.14 Path.exists(): never raises; EACCES reads False."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses a mode-000 dir")
@pytest.mark.parametrize("py", ["running", "py314-exists"])
def test_an_untraversable_dir_raises_never_reads_absent(tmp_path, monkeypatch, py):
    """Python 3.14's Path.exists() returns False on EACCES (3.13 raised) —
    the strict reader must not call that 'absent' (path_present), on ANY
    Python: the py314-exists case emulates 3.14 on this interpreter."""
    if py == "py314-exists":
        monkeypatch.setattr(Path, "exists", _py314_exists)
    d = tmp_path / "cfg"
    d.mkdir()
    (d / "device_config.yaml").write_text("owner:\n  long_name: keep-me\n")
    d.chmod(0)
    try:
        if py == "py314-exists":
            assert (d / "device_config.yaml").exists() is False   # trap is live
        with patch("utils.device_config_store._get_config_path",
                   return_value=d / "device_config.yaml"):
            with pytest.raises(OSError):
                dcs._load_strict()
    finally:
        d.chmod(0o700)
