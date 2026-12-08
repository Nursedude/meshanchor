"""A saved-settings store that EXISTS but cannot be read is never replayed
as "nothing saved" — on ANY Python (hfm #1/#2). MeshForge twin: the same
file name under MeshForge's tests/.

Before: ``load_device_config`` mapped a parse error, a non-mapping file and
(on Python 3.14, where ``Path.exists()`` returns False on EACCES) an
untraversable config dir to ``{}``, and ``apply_saved_config`` answered
``(True, "No saved device settings to apply")`` — the operator's lora /
owner settings were silently never re-applied after a meshtasticd restart.
Now ``load_device_config`` IS the tri-state reader and the replay fails loud.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from utils import device_config_store as dcs


def _py314_exists(self, *, follow_symlinks=True):
    """Python 3.14 Path.exists(): never raises; EACCES reads False."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "cfg" / "device_config.yaml"
    path.parent.mkdir()
    with patch("utils.device_config_store._get_config_path", return_value=path), \
            patch("utils.device_config_store._fix_file_ownership"):
        yield path


@pytest.fixture
def locked_store(store, monkeypatch):
    store.write_text("lora:\n  modem_preset: SHORT_TURBO\n")
    monkeypatch.setattr(Path, "exists", _py314_exists)
    store.parent.chmod(0)
    try:
        yield store
    finally:
        store.parent.chmod(0o700)


DAMAGED = {"parse_error": "lora: [unclosed\n", "not_a_mapping": "- a\n- b\n"}
needs_non_root = pytest.mark.skipif(os.geteuid() == 0,
                                    reason="root traverses a mode-000 dir")


def test_absent_store_reads_empty(store):
    assert dcs.load_device_config() == {}


def test_empty_file_reads_empty(store):
    store.write_text("")
    assert dcs.load_device_config() == {}


@pytest.mark.parametrize("text", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_damaged_store_raises_never_reads_empty(store, text):
    store.write_text(text)
    with pytest.raises(dcs.DeviceConfigUnreadable):
        dcs.load_device_config()


@needs_non_root
def test_an_untraversable_store_raises_never_reads_empty(locked_store):
    assert locked_store.exists() is False          # the 3.14 trap is live
    with pytest.raises(OSError):
        dcs.load_device_config()


@pytest.mark.parametrize("text", DAMAGED.values(), ids=DAMAGED.keys())
def test_replay_of_a_damaged_store_fails_and_says_so(store, text):
    store.write_text(text)
    cli = MagicMock()
    ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "not re-applied" in msg.lower() and "No saved device settings" not in msg
    cli.run.assert_not_called()


@needs_non_root
def test_replay_of_an_untraversable_store_fails_and_says_so(locked_store):
    cli = MagicMock()
    ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "not re-applied" in msg.lower() and "PermissionError" in msg
    cli.run.assert_not_called()


def test_replay_of_an_absent_store_is_still_a_clean_noop(store):
    cli = MagicMock()
    assert dcs.apply_saved_config(cli) == (True, "No saved device settings to apply")
    cli.run.assert_not_called()


# ---- a mis-shaped SECTION (Fable r1 pre_existing, folded) ----------------
# `lora: 5` raised AttributeError out of the replay; the TUI then said
# "Restart failed" for a restart that succeeded. A bare `lora:` is empty.

@pytest.mark.parametrize("text", ["lora: 5\nowner:\n  long_name: keep\n",
                                  "lora: [a]\nowner:\n  long_name: keep\n"],
                         ids=["scalar", "list"])
def test_a_misshaped_section_is_named_and_the_rest_replays(store, text):
    store.write_text(text)
    cli = MagicMock()
    cli.run.return_value = MagicMock(success=True)
    with patch("utils.device_config_store.time.sleep"):
        ok, msg = dcs.apply_saved_config(cli)
    assert ok is False
    assert "lora: not a settings list" in msg and "NOT re-applied" in msg
    assert "long_name=keep: OK" in msg


def test_a_bare_section_reads_empty_not_failed(store):
    store.write_text("lora:\nowner:\n  long_name: keep\n")
    cli = MagicMock()
    cli.run.return_value = MagicMock(success=True)
    with patch("utils.device_config_store.time.sleep"):
        ok, msg = dcs.apply_saved_config(cli)
    assert ok is True and "long_name=keep: OK" in msg
