"""
Tests for path utilities.

Run: python3 -m pytest tests/test_paths.py -v
"""

import pytest
import os
from pathlib import Path
from unittest.mock import patch

from utils.paths import get_real_user_home, get_real_username


class TestGetRealUserHome:
    """Tests for get_real_user_home function."""

    def test_normal_user(self):
        """Test returns home when running as normal user."""
        with patch.dict(os.environ, {'USER': 'testuser'}, clear=True):
            with patch('pathlib.Path.home', return_value=Path('/home/testuser')):
                result = get_real_user_home()

                assert isinstance(result, Path)
                assert str(result) == '/home/testuser'

    def test_with_sudo_user(self):
        """Test returns real user home when running with sudo."""
        with patch.dict(os.environ, {'SUDO_USER': 'testuser'}):
            result = get_real_user_home()

            assert result == Path('/home/testuser')

    def test_sudo_user_root(self):
        """Test handles SUDO_USER=root correctly."""
        with patch.dict(os.environ, {'SUDO_USER': 'root', 'LOGNAME': ''}, clear=True):
            with patch('pathlib.Path.home') as mock_home:
                mock_home.return_value = Path('/root')
                result = get_real_user_home()

                # Should fall back to Path.home() when SUDO_USER is root
                assert result == Path('/root')

    def test_empty_sudo_user(self):
        """Test handles empty SUDO_USER."""
        with patch.dict(os.environ, {'SUDO_USER': '', 'LOGNAME': ''}, clear=True):
            with patch('pathlib.Path.home') as mock_home:
                mock_home.return_value = Path('/home/default')
                result = get_real_user_home()

                # Empty SUDO_USER should fall back
                assert result == Path('/home/default')


class TestGetRealUsername:
    """Tests for get_real_username function."""

    def test_normal_user(self):
        """Test returns current user when not running with sudo."""
        with patch.dict(os.environ, {'USER': 'normaluser'}, clear=False):
            if 'SUDO_USER' in os.environ:
                del os.environ['SUDO_USER']

            result = get_real_username()

            assert isinstance(result, str)
            assert len(result) > 0

    def test_with_sudo_user(self):
        """Test returns real username when running with sudo."""
        with patch.dict(os.environ, {'SUDO_USER': 'realuser', 'USER': 'root'}):
            result = get_real_username()

            assert result == 'realuser'


class TestReticulumPathsDiscovery:
    """Tests for ETC_DISCOVERY directory in ReticulumPaths."""

    def test_discovery_constant_exists(self):
        """ETC_DISCOVERY path constant is defined."""
        from utils.paths import ReticulumPaths
        assert ReticulumPaths.ETC_DISCOVERY == (
            Path('/etc/reticulum/storage/discovery')
        )

    def test_ensure_system_dirs_creates_discovery(self, tmp_path):
        """ensure_system_dirs creates the discovery directory."""
        from utils.paths import ReticulumPaths

        # Temporarily override class paths to use tmp_path
        orig_base = ReticulumPaths.ETC_BASE
        orig_storage = ReticulumPaths.ETC_STORAGE
        orig_discovery = ReticulumPaths.ETC_DISCOVERY
        orig_ratchets = ReticulumPaths.ETC_RATCHETS
        orig_resources = ReticulumPaths.ETC_RESOURCES
        orig_cache = ReticulumPaths.ETC_CACHE
        orig_announce = ReticulumPaths.ETC_ANNOUNCE_CACHE
        orig_ifaces = ReticulumPaths.ETC_INTERFACES

        try:
            ReticulumPaths.ETC_BASE = tmp_path / 'reticulum'
            ReticulumPaths.ETC_STORAGE = tmp_path / 'reticulum' / 'storage'
            ReticulumPaths.ETC_DISCOVERY = (
                tmp_path / 'reticulum' / 'storage' / 'discovery'
            )
            ReticulumPaths.ETC_RATCHETS = (
                tmp_path / 'reticulum' / 'storage' / 'ratchets'
            )
            ReticulumPaths.ETC_RESOURCES = (
                tmp_path / 'reticulum' / 'storage' / 'resources'
            )
            ReticulumPaths.ETC_CACHE = (
                tmp_path / 'reticulum' / 'storage' / 'cache'
            )
            ReticulumPaths.ETC_ANNOUNCE_CACHE = (
                tmp_path / 'reticulum' / 'storage' / 'cache' / 'announces'
            )
            ReticulumPaths.ETC_INTERFACES = (
                tmp_path / 'reticulum' / 'interfaces'
            )

            result = ReticulumPaths.ensure_system_dirs()

            assert result is True
            assert ReticulumPaths.ETC_DISCOVERY.is_dir()
        finally:
            ReticulumPaths.ETC_BASE = orig_base
            ReticulumPaths.ETC_STORAGE = orig_storage
            ReticulumPaths.ETC_DISCOVERY = orig_discovery
            ReticulumPaths.ETC_RATCHETS = orig_ratchets
            ReticulumPaths.ETC_RESOURCES = orig_resources
            ReticulumPaths.ETC_CACHE = orig_cache
            ReticulumPaths.ETC_ANNOUNCE_CACHE = orig_announce
            ReticulumPaths.ETC_INTERFACES = orig_ifaces


class TestPathConsistency:
    """Test consistency between path functions."""

    def test_home_contains_username(self):
        """Test that home path is consistent with username."""
        with patch.dict(os.environ, {'SUDO_USER': 'testuser'}):
            home = get_real_user_home()
            user = get_real_username()

            assert user in str(home)


# =============================================================================
# ReticulumPaths Discovery (added for diagnostics/Q&A)
# =============================================================================


class TestReticulumPathsResolution:
    """Test ReticulumPaths config resolution order and edge cases.

    These tests validate the 3-tier resolution that mirrors RNS.Reticulum.__init__:
      1. /etc/reticulum/config (system-wide)
      2. ~/.config/reticulum/config (XDG-style)
      3. ~/.reticulum/config (traditional fallback)

    Critical for diagnostics: when a user says "I edited my config but nothing
    changed", the answer is usually that they edited the wrong file.
    """

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_etc_reticulum_highest_priority(self, mock_home):
        """System-wide /etc/reticulum wins when both dir and config file exist."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return str(self_path) == '/etc/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                assert ReticulumPaths.get_config_dir() == Path('/etc/reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_xdg_when_etc_missing(self, mock_home):
        """XDG config wins when /etc/reticulum doesn't exist."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) in ('/home/testuser/.config/reticulum',)

        def mock_is_file(self_path):
            return str(self_path) == '/home/testuser/.config/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                assert ReticulumPaths.get_config_dir() == Path('/home/testuser/.config/reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_traditional_fallback(self, mock_home):
        """~/.reticulum is the fallback when nothing else exists."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_dir()
                assert result == Path('/home/testuser/.reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_config_file_returned_from_config_dir(self, mock_home):
        """get_config_file() appends 'config' to get_config_dir()."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_file()
                assert result == Path('/home/testuser/.reticulum/config')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_interfaces_dir_under_config_dir(self, mock_home):
        """get_interfaces_dir() returns config_dir/interfaces."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return str(self_path) == '/etc/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                result = ReticulumPaths.get_interfaces_dir()
                assert result == Path('/etc/reticulum/interfaces')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_sudo_user_gets_correct_home(self, mock_home):
        """Under sudo, paths resolve to real user's home, not /root."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_dir()
                # Should be /home/wh6gxz, NOT /root
                assert '/root' not in str(result)
                assert 'testuser' in str(result)

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_etc_dir_without_config_file_skipped(self, mock_home):
        """/etc/reticulum exists but has no config file => skip to next tier."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return False

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                result = ReticulumPaths.get_config_dir()
                assert result == Path('/home/testuser/.reticulum')

    def test_system_paths_are_absolute(self):
        """All static system paths should be absolute."""
        from utils.paths import ReticulumPaths
        assert ReticulumPaths.ETC_BASE.is_absolute()
        assert ReticulumPaths.ETC_STORAGE.is_absolute()
        assert ReticulumPaths.ETC_RATCHETS.is_absolute()
        assert ReticulumPaths.ETC_CACHE.is_absolute()
        assert ReticulumPaths.ETC_INTERFACES.is_absolute()

    def test_storage_subdirs_under_etc_base(self):
        """Storage, ratchets, cache are all under /etc/reticulum."""
        from utils.paths import ReticulumPaths
        assert str(ReticulumPaths.ETC_STORAGE).startswith(str(ReticulumPaths.ETC_BASE))
        assert str(ReticulumPaths.ETC_RATCHETS).startswith(str(ReticulumPaths.ETC_STORAGE))
        assert str(ReticulumPaths.ETC_CACHE).startswith(str(ReticulumPaths.ETC_STORAGE))

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/testuser'))
    def test_meshanchor_paths_use_real_user_home(self, mock_home):
        """MeshAnchorPaths should use get_real_user_home, not Path.home()."""
        from utils.paths import MeshAnchorPaths

        config_dir = MeshAnchorPaths.get_config_dir()
        data_dir = MeshAnchorPaths.get_data_dir()
        cache_dir = MeshAnchorPaths.get_cache_dir()

        # All should be under /home/testuser, not /root
        for d in (config_dir, data_dir, cache_dir):
            assert '/root' not in str(d), f"{d} should not be under /root"
            assert 'testuser' in str(d), f"{d} should be under testuser's home"

    def test_resolve_home_for_user_uses_pwd(self):
        """_resolve_home_for_user uses pwd module for real home lookup."""
        from utils.paths import _resolve_home_for_user
        import pwd

        # Test with current user - should match pwd database
        try:
            current_user = os.environ.get('USER', 'root')
            expected = Path(pwd.getpwnam(current_user).pw_dir)
            result = _resolve_home_for_user(current_user)
            assert result == expected
        except KeyError:
            pytest.skip("Current user not in passwd database")

    def test_resolve_home_for_nonexistent_user(self):
        """_resolve_home_for_user falls back to /home/<user> for unknown users."""
        from utils.paths import _resolve_home_for_user

        result = _resolve_home_for_user('nonexistent_user_xyz_12345')
        assert result == Path('/home/nonexistent_user_xyz_12345')


class TestReticulumClientConfigdir:
    """ReticulumPaths.ensure_rns_client_configdir() — the ONE source of the
    gateway's RNS client configdir, so the process singleton's resourcepath is
    deterministic (gw-resourcepath-determinism, ported from MeshForge
    2026-06-27). The FIXED location + NO-interface config are the two
    load-bearing invariants."""

    def _call(self, tmp_path, instance="volcano", rpc="deadbeef"):
        from utils.paths import ReticulumPaths
        with patch("tempfile.gettempdir", return_value=str(tmp_path)), \
             patch.object(ReticulumPaths, "get_configured_instance_name",
                          return_value=instance), \
             patch.object(ReticulumPaths, "get_shared_rpc_key",
                          return_value=rpc):
            return ReticulumPaths.ensure_rns_client_configdir()

    def test_returns_canonical_meshanchor_rns_client(self, tmp_path):
        d = self._call(tmp_path)
        assert d == os.path.join(str(tmp_path), "meshanchor_rns_client")

    def test_deterministic_same_path_each_call(self, tmp_path):
        # The whole point: two callers (bridge + node_tracker) get the SAME dir.
        assert self._call(tmp_path) == self._call(tmp_path)

    def test_writes_no_interface_client_config(self, tmp_path):
        d = self._call(tmp_path)
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "share_instance = Yes" in cfg
        assert "[reticulum]" in cfg
        # Invariant: NO interface section ([[...]]) — would bind ports rnsd owns.
        assert "[[" not in cfg

    def test_includes_instance_name_and_rpc_key(self, tmp_path):
        d = self._call(tmp_path, instance="volcano ai rns", rpc="ab12cd")
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "instance_name = volcano ai rns" in cfg
        assert "rpc_key = ab12cd" in cfg

    def test_omits_rpc_key_when_unpinned(self, tmp_path):
        d = self._call(tmp_path, rpc=None)
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "rpc_key" not in cfg


class TestInstanceNameUnreadableLeavesAWitness:
    """An unreadable RNS config still returns 'default' — 9 callers take a
    plain str — so the degraded state wears a healthy-looking value. It must
    at least be VISIBLE (honest_failure_modes #9: every swallow gets a
    witness). MeshForge hit this class from the other direction 2026-08-05,
    where a watchdog probed a stale @rns name for 8.8 days while its probes
    read healthy/indeterminate; MeshAnchor is not affected by that defect
    (its get_config_file() already prefers /etc/reticulum), but the silent
    fallback is the same shape.
    """

    def test_unreadable_config_warns(self, caplog):
        from utils.paths import ReticulumPaths
        with patch.object(ReticulumPaths, "get_config_file",
                          return_value=Path("/nonexistent/reticulum/config")):
            with caplog.at_level("WARNING", logger="utils.paths"):
                assert ReticulumPaths.get_configured_instance_name() == "default"
        msg = " ".join(r.getMessage() for r in caplog.records)
        assert "unreadable" in msg, (
            "an unreadable config fell back to 'default' with NO witness — "
            "the operator cannot tell it from a config that simply omits "
            "the directive")

    def test_omitted_directive_is_silent_and_defaults(self, tmp_path, caplog):
        """The LEGITIMATE default: config readable, directive absent. RNS
        itself resolves that to 'default', so it must NOT warn — or the
        witness becomes noise on every normally-configured box."""
        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  enable_transport = True\n")
        from utils.paths import ReticulumPaths
        with patch.object(ReticulumPaths, "get_config_file", return_value=cfg):
            with caplog.at_level("WARNING", logger="utils.paths"):
                assert ReticulumPaths.get_configured_instance_name() == "default"
        assert not [r for r in caplog.records if "unreadable" in r.getMessage()]


# ── path_present: strict existence (Python 3.14 exists() swallows EACCES) ────
# Ported from MeshForge tests/test_paths.py (2026-12-07). 3.13.5 Path.exists()
# RAISED PermissionError under a 0000 dir; 3.14.10 RETURNS False.

_ROOT = os.geteuid() == 0


def py314_exists(self, *, follow_symlinks=True):
    """Python 3.14's Path.exists() semantics on ANY interpreter."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


@pytest.mark.parametrize("impl", ["paths", "mqtt_settings"])
def test_strict_existence_twins_share_one_errno_table(tmp_path, monkeypatch, impl):
    """mqtt_settings may import the stdlib only, so it carries a TWIN of
    path_present; both must answer every state identically (hfm #5)."""
    if impl == "paths":
        from utils.paths import path_present as present
    else:
        from monitoring.mqtt_settings import _present as present
    monkeypatch.setattr(Path, "exists", py314_exists)   # neither may lean on it
    f = tmp_path / "f"
    f.write_text("x")
    assert present(f) is True
    assert present(tmp_path / "missing") is False
    assert present(f / "under-a-file") is False          # ENOTDIR = absent
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(OSError):                         # ELOOP: broken, not absent
        present(loop)
    assert present(loop, follow_symlinks=False) is True
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    assert present(dangling) is False
    assert present(dangling, follow_symlinks=False) is True
    if not _ROOT:
        d = tmp_path / "d"
        d.mkdir()
        (d / "x").write_text("x")
        os.chmod(d, 0o000)
        try:
            assert (d / "x").exists() is False           # the 3.14 trap is live
            with pytest.raises(PermissionError):
                present(d / "x")
        finally:
            os.chmod(d, 0o700)


#: COUNTED per (file, stripped probe line), FROZEN, may only SHRINK — the
#: MeshAnchor sites of the class not yet converted (2026-12-07).
EXISTS_ABSENT_BASELINE = {
    ("src/utils/user_unit_templates.py", "if not path.exists():"): 1,
    ("src/utils/meshtasticd_overlay.py", "if not config_d.is_dir():"): 1,
}

_PROBE = (r"\.(exists|is_file|is_dir)\((follow_symlinks=\w+)?\)"
          r"|os\.path\.(exists|isfile|isdir|lexists)\(")
_STATE = r"""["'][a-z_]*(absent|unset)["']|\b[A-Z_]*ABSENT\b|\bUNSET\b"""


def _exists_absent_sites():
    import collections
    import re
    root = Path(__file__).resolve().parent.parent
    probe, state = re.compile(_PROBE), re.compile(_STATE)
    hits = collections.Counter()
    for top in ("src", "scripts"):
        for py in sorted((root / top).rglob("*.py")):
            lines = py.read_text(encoding="utf-8", errors="replace").splitlines()
            for i, line in enumerate(lines):
                if not probe.search(line.split("#", 1)[0]):
                    continue
                window = [l.split("#", 1)[0] for l in lines[max(0, i - 2):i + 4]]
                if any(state.search(w) for w in window):
                    hits[(str(py.relative_to(root)), line.strip())] += 1
    return hits


def test_no_reader_maps_exists_false_to_absent():
    """Guard (ported): an existence probe within 2 lines before / 3 after an
    absent/unset state, in src/ or scripts/ — those probes return False on
    EACCES (Path.* since 3.14, os.path.* always). Use utils.paths.path_present.
    BLIND to a state held in a variable or mapped later, and to state words
    outside this vocabulary (see MeshForge's per-reader matrix)."""
    hits = _exists_absent_sites()
    new = sorted(f"{k} ×{n - EXISTS_ABSENT_BASELINE.get(k, 0)}"
                 for k, n in hits.items() if n > EXISTS_ABSENT_BASELINE.get(k, 0))
    assert not new, ("existence probe feeding an absent/unset state (EACCES "
                     f"reads False) — use utils.paths.path_present: {new}")


def test_exists_absent_baseline_only_shrinks():
    hits = _exists_absent_sites()
    stale = sorted(f"{k}: baseline {n}, now {hits.get(k, 0)}"
                   for k, n in EXISTS_ABSENT_BASELINE.items() if hits.get(k, 0) < n)
    assert not stale, f"lower/remove fixed sites in EXISTS_ABSENT_BASELINE: {stale}"
