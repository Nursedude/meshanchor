"""
Pytest configuration for MeshAnchor test suite.

Handles CI-specific settings:
- Auto-skip hardware-dependent tests in CI
- Timeout defaults
- Fixtures for common mocks
- Shared TUI handler test infrastructure (FakeDialog, make_handler_context)
"""

import itertools
import os
import sys
import warnings
import weakref
from contextlib import ExitStack

from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

# Ensure src and launcher_tui are importable for handler tests
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

# utils.live_store_guard: this suite isolates its own stores (the session
# fixtures below), so the session-driver guard stands down — set at IMPORT so
# collection-time constructions are covered too.
os.environ["LIVE_STORE_GUARD_UNDER_PYTEST"] = "1"

# Detect CI environment
CI = os.environ.get('CI', 'false').lower() == 'true'
MESHANCHOR_CI = os.environ.get('MESHANCHOR_CI', 'false').lower() == 'true'


# The host fence (refusing sudo/pkill/systemctl-mutations) lives in
# tests/host_fence.py — BYTE-LOCKED with MeshForge's (scripts/parity_check.py),
# installed in pytest_configure below. Twin of MeshForge 59d2c056 / fb8de218.
from tests.host_fence import _install_sudo_fence  # noqa: E402
from tests.host_fence import _release_log as _fence_release_log  # noqa: E402
from tests import radio_exec_fence  # noqa: E402  (MF 12-07 live-radio write)
from tests import basetemp_clean  # noqa: E402
from tests.host_fence import _report_lines as _fence_report_lines  # noqa: E402


def pytest_unconfigure(config):
    """Remove this run's refusal LOG — never the fence dir.

    2026-11-20: the fence is one shared dir per (uid, shim content), never
    deleted: a dir removed at exit (or by a reaper) unfenced any child a test
    left running — it got the REAL sudo/pkill. Before this, MeshAnchor never
    released its per-run fence at all (every run leaked one into tmpfs /tmp).
    The per-run FALLBACK dir's release is deliberately none — see
    tests/host_fence.py."""
    _fence_release_log(getattr(config, "_mf_host_fence_log", None))
    _uninstall = getattr(config, "_mf_radio_exec_uninstall", None)
    if _uninstall is not None:
        _uninstall()
    basetemp_clean.clean(config, getattr(config, "_mf_exitstatus", 1))


def pytest_report_header(config):
    """Host-fence witness (tests/host_fence.py); silent when healthy."""
    return _fence_report_lines() or None


def pytest_configure(config):
    """Register custom markers."""
    # No test may EXEC the meshtastic CLI (MF 2026-12-07 22:11 — a probe's TUI
    # re-apply wrote a live radio's MQTT server to `m`). Unconditional, and
    # here rather than a session fixture so COLLECTION is fenced too.
    config._mf_radio_exec_uninstall = radio_exec_fence.install()
    if os.environ.get("MF_TESTS_ALLOW_REAL_SUDO") != "1":
        (config._mf_host_fence_dir, config._mf_host_fence_log,
         config._mf_host_fence_shared) = _install_sudo_fence()
    config.addinivalue_line(
        "markers", "hardware: mark test as requiring hardware (skipped in CI)"
    )
    config.addinivalue_line(
        "markers", "slow: mark test as slow (may be skipped with --fast)"
    )
    config.addinivalue_line(
        "markers", "network: mark test as requiring network access"
    )


def pytest_sessionfinish(session, exitstatus):
    """Shut down global background state before pytest closes IO.

    - event_bus thread pool: background workers in src/utils/event_bus.py
      otherwise fire callbacks (e.g. StatusBar._on_service_event) that log
      to pytest-closed streams, producing `ValueError: I/O operation on
      closed file` noise.
    - meshtastic thread guard: src/utils/meshtastic_connection.py globally
      mutates `threading.excepthook` on import. Restore it here so the
      hook doesn't leak into later tooling that shares the process.
    """
    session.config._mf_exitstatus = int(exitstatus)
    try:
        from utils.event_bus import event_bus
        event_bus.shutdown()
    except Exception as e:
        warnings.warn(f"event_bus shutdown failed: {e}", stacklevel=2)

    try:
        from utils.meshtastic_connection import uninstall_meshtastic_thread_guard
        uninstall_meshtastic_thread_guard()
    except ImportError:
        pass
    except Exception as e:
        warnings.warn(f"thread guard uninstall failed: {e}", stacklevel=2)


_mqtt_started = weakref.WeakSet()
try:
    from paho.mqtt.client import Client as _PahoClient
except ImportError:
    pass
else:
    _paho_loop_start = _PahoClient.loop_start

    def _tracked_loop_start(self, *a, **k):
        _mqtt_started.add(self)
        return _paho_loop_start(self, *a, **k)
    _PahoClient.loop_start = _tracked_loop_start


@pytest.fixture(autouse=True)
def _stop_leaked_mqtt_clients():
    """No MQTT client outlives its test: it retries for ever, and while a later
    test fakes time.sleep its wait is a busy loop (CI run 51900455249)."""
    yield
    for client in list(_mqtt_started):
        _mqtt_started.discard(client)
        thread = getattr(client, "_thread", None)
        if thread is None or not thread.is_alive():
            continue
        try:
            client.disconnect()
        except Exception:           # a test may have broken it on purpose
            pass
        _PahoClient.loop_stop(client)


@pytest.fixture(autouse=True)
def _reset_event_bus_subscribers():
    """Clear event_bus subscribers between tests.

    Prevents stale callbacks (e.g. a StatusBar instance from a prior test)
    from firing on the shared thread pool after their owning test has torn
    down, which would otherwise log to a pytest-closed stream.
    """
    yield
    try:
        from utils.event_bus import event_bus
        event_bus.clear_subscribers()
    except Exception as e:
        warnings.warn(f"event_bus.clear_subscribers failed: {e}", stacklevel=2)


def _clear_all_service_check_caches():
    """Clear the TTL cache regardless of how the test imported the
    module. Some tests use `from src.utils.service_check import ...`
    and others use `from utils.service_check import ...`; Python
    treats those as two separate modules with their own caches, so
    we have to clear every loaded variant.
    """
    import sys
    for module_name in ("utils.service_check", "src.utils.service_check"):
        mod = sys.modules.get(module_name)
        if mod is not None:
            try:
                mod.clear_service_cache()
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _reset_service_check_cache():
    """Clear the `check_service` TTL cache between every test.

    The cache cuts production load from dashboard polling but it
    persists across in-process pytest runs, so a real `check_service`
    call in test A pollutes the cache and short-circuits a mocked
    `check_service` call in test B (e.g. test_status_consistency
    mocks subprocess.run but never sees the call because the cache
    hits first). Clearing before AND after keeps tests independent
    regardless of order.
    """
    _clear_all_service_check_caches()
    yield
    _clear_all_service_check_caches()


# Track RNSMeshtasticBridge instances so we can stop leaked background threads.
# Threads like _bridge_loop otherwise keep calling emit_service_status after
# pytest closes captured streams, producing "I/O operation on closed file" noise.
# Module-level WeakSet is per-process; each pytest-xdist worker has its own.
_live_bridges: "weakref.WeakSet" = weakref.WeakSet()


def _install_bridge_tracker():
    """Wrap RNSMeshtasticBridge.__init__ once to register instances."""
    try:
        from gateway.rns_bridge import RNSMeshtasticBridge
    except Exception:
        return

    if getattr(RNSMeshtasticBridge.__init__, "_meshanchor_tracked", False):
        return

    original_init = RNSMeshtasticBridge.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        _live_bridges.add(self)

    tracked_init._meshanchor_tracked = True  # type: ignore[attr-defined]
    RNSMeshtasticBridge.__init__ = tracked_init


_install_bridge_tracker()


@pytest.fixture(autouse=True)
def _stop_leaked_bridges():
    """Stop any RNSMeshtasticBridge instances still running after a test."""
    yield
    for bridge in list(_live_bridges):
        try:
            if getattr(bridge, "_running", False):
                bridge.stop()
            else:
                # Ensure background threads that only check _stop_event wake up.
                stop_event = getattr(bridge, "_stop_event", None)
                if stop_event is not None:
                    stop_event.set()
        except Exception as e:
            warnings.warn(f"bridge teardown failed: {e}", stacklevel=2)


@pytest.fixture(autouse=True)
def _isolate_meshtastic_cli_connection():
    """Every test starts from the DEFAULT meshtastic CLI connection and never
    touches the real saved one (2026-10-30). commands.meshtastic now persists
    the operator's choice (Settings > Meshtastic Connection) in
    ~/.config/meshanchor/meshtastic_cli.json and loads it lazily into module
    globals — so without this, an operator's saved serial port would decide
    test verdicts, a test could WRITE the operator's file, and one test's
    set_connection would leak into the next. Both import aliases (see
    _reset_node_tracker_singleton). Tests that exercise persistence patch
    _read_persisted/_write_persisted themselves.
    """
    # Import it HERE (r5 #8): a test that imports it lazily, first in the
    # run, would otherwise reach the operator's real file.
    try:
        import commands.meshtastic  # noqa: F401
    except Exception:            # minimal-deps profile — nothing to isolate
        pass
    attrs = ("_connection_type", "_connection_value", "_persisted_loaded",
             "_explicit_in_process", "_persisted_seen_stamp",
             "_read_persisted", "_write_persisted", "_persisted_stamp")
    saved = []
    for name in ("commands.meshtastic", "src.commands.meshtastic"):
        mod = sys.modules.get(name)
        if mod is None or not hasattr(mod, "_persisted_loaded"):
            continue
        saved.append((mod, {a: getattr(mod, a) for a in attrs if hasattr(mod, a)}))
        mod._connection_type, mod._connection_value = "localhost", "localhost"
        mod._persisted_loaded = True               # nothing is read from disk
        mod._explicit_in_process = False
        mod._persisted_seen_stamp = None
        mod._persisted_stamp = lambda: None
        mod._read_persisted = lambda: {}
        mod._write_persisted = lambda t, v: True   # nothing is written to disk
    yield
    for mod, vals in saved:
        for a, v in vals.items():
            setattr(mod, a, v)


@pytest.fixture(autouse=True)
def _reset_node_tracker_singleton():
    """Give every test a fresh node-tracker singleton.

    The bridge now SHARES the ``get_node_tracker()`` singleton instead of
    building a private ``UnifiedNodeTracker`` (2026-09-22, the fix for the
    shutdown clobber: two trackers over one node_cache.json, the stale one
    flushing last). Without this reset the second test to construct a bridge
    would inherit the first test's node set — cross-test leakage that surfaces
    as a flake in whichever test reads the population next, nowhere near the
    test that dirtied it.

    BOTH import aliases are reset, for exactly the reason
    ``_isolate_node_cache_files`` gives below: ``sys.path`` carries the repo
    root AND ``src/``, so ``gateway.node_tracker`` and
    ``src.gateway.node_tracker`` are two module objects holding two
    independent ``_node_tracker`` globals. Resetting the one in front of you
    leaves the other handing the next test a used tracker.

    Runs on setup as well as teardown: a test that leaks despite this (an
    xdist crash, a fixture that errors) must not poison its successor.
    """
    def _reset():
        for name in ("gateway.node_tracker", "src.gateway.node_tracker"):
            mod = sys.modules.get(name)
            reset = getattr(mod, "reset_node_tracker", None)
            if reset is not None:
                reset()

    _reset()
    yield
    _reset()


_ISOLATION_SEQ = {}


def _fresh_isolation_dir(root):
    """A NEW, empty directory under ``root`` — O(1), never a scan (CI-1 twin
    port of MeshForge dcf6d571, 2026-11-26).

    ``tmp_path_factory.mktemp`` (and every ``tmp_path`` request) picks its number
    by scanning EVERY entry of the basetemp root, so paying it per test in an
    autouse fixture made the suite quadratic in its own size (MeshForge
    cProfile diff 11-18: +98.6 ms/test late in the run; the gate is
    ``tests/test_conftest_tmp_cost.py``). Children are sharded 1,000 per parent
    so no directory grows without bound; ``exist_ok=False`` + skip means a test
    is never handed a directory that already existed."""
    root = Path(root)
    seq = _ISOLATION_SEQ.setdefault(str(root), itertools.count())
    while True:
        n = next(seq)
        d = root / f"s{n // 1000:04d}" / f"t{n % 1000:03d}"
        d.parent.mkdir(exist_ok=True)
        try:
            d.mkdir(exist_ok=False)
            return d
        except FileExistsError:
            continue


@pytest.fixture(scope="session")
def _isolation_root(tmp_path_factory):
    """ONE ``mktemp`` for the session; per-test children via ``_fresh_isolation_dir``."""
    return tmp_path_factory.mktemp("per_test_isolation")


@pytest.fixture
def _per_test_isolation_dir(_isolation_root):
    """ONE fresh empty directory per test for the autouse isolation fixtures.
    Function-scoped, but it requests only the SESSION root — the CI-1 gate
    allows exactly this shape."""
    return _fresh_isolation_dir(_isolation_root)


@pytest.fixture(autouse=True)
def _isolate_mosquitto_scan(_per_test_isolation_dir):
    """The mosquitto config scan reads an empty tmp tree, never the box's real
    /etc/mosquitto (MeshForge twin, 2026-12-04: the manager box carries a live
    01-meshanchor.conf on 1883 and CI has no /etc/mosquitto, so a verdict
    depended on the machine). A test that patches MESHANCHOR_CONF_PATH itself
    still wins. Imported HERE so a lazy first import cannot slip past."""
    try:
        import utils.mosquitto_conf_scan  # noqa: F401
    except Exception:            # minimal-deps profile — nothing to isolate
        pass
    etc_confd = _per_test_isolation_dir / "etc-mosquitto" / "conf.d"
    saved = []
    for name in ("utils.mosquitto_conf_scan", "src.utils.mosquitto_conf_scan"):
        mod = sys.modules.get(name)
        if mod is None or not hasattr(mod, "_default_conf_dir"):
            continue
        real = mod.MESHANCHOR_CONF_PATH
        saved.append((mod, "_default_conf_dir", mod._default_conf_dir))
        mod._default_conf_dir = (
            lambda _m=mod, _r=real, _t=etc_confd:
            _t if _m.MESHANCHOR_CONF_PATH == _r else _m.MESHANCHOR_CONF_PATH.parent)
    # the login probe (utils.broker_exposure) never asks this box's live broker
    # or any service port; a test's own server is on an ephemeral port
    try:
        import utils.broker_exposure as _exposure
    except Exception:            # minimal-deps profile — nothing to isolate
        _exposure = None
    if _exposure is not None:
        def _no_live(host, port, timeout, _real=_exposure._connect):
            if port < 10000:
                raise ConnectionRefusedError("tests never ask a live broker")
            return _real(host, port, timeout)

        def _no_sockets(port, _real=_exposure._sockets):
            return [] if port < 10000 else _real(port)
        for attr, fake in (("_connect", _no_live), ("_sockets", _no_sockets)):
            saved.append((_exposure, attr, getattr(_exposure, attr)))
            setattr(_exposure, attr, fake)
    yield
    for mod, attr, fn in saved:
        setattr(mod, attr, fn)


@pytest.fixture(autouse=True)
def _isolate_node_cache_files(_per_test_isolation_dir):
    """Keep the node-cache writers out of the operator's live data directory.

    ``UnifiedNodeTracker._save_cache`` writes TWO files: the one
    ``get_cache_file()`` names (``~/.config/meshanchor/node_cache.json``) and
    an operator-owned copy at ``MeshAnchorPaths.rns_nodes_cache_path()``
    (``~/.cache/meshanchor/rns_nodes.json``). Any test that constructs a bare
    ``UnifiedNodeTracker()`` therefore reads and overwrites real fleet data —
    on meshanchor-server those are 11.3 MB and 8.9 MB of live node state that
    the map and the LXMF probes read.

    Autouse and suite-wide on purpose. A per-file guard only holds until the
    next test file constructs a tracker, so this is a gate, not a convention:
    a test's verdict must not depend on which box ran it, and neither must its
    side effects (feedback_tests_must_pin_ambient_state).

    Tests that assert on cache CONTENT patch these to their own tmp paths;
    an inner patch wins, so this only catches what would otherwise escape.

    BOTH import aliases are patched. ``sys.path`` carries the repo root and
    ``src/``, so ``gateway.node_tracker`` and ``src.gateway.node_tracker`` are
    two distinct module objects holding two distinct ``UnifiedNodeTracker``
    classes — patching one leaves the other writing to the live path, and
    MeshAnchor's tests use both (``test_gateway_integration`` imports via
    ``src.``). Patching only the alias in front of you is precisely the
    half-covered guard this fixture exists to prevent.
    """
    root = _per_test_isolation_dir   # CI-1: O(1), never the basetemp scan
    targets = [
        ('utils.paths.MeshAnchorPaths.rns_nodes_cache_path', root / "rns_nodes.json"),
        ('src.utils.paths.MeshAnchorPaths.rns_nodes_cache_path', root / "rns_nodes.json"),
        ('gateway.node_tracker.UnifiedNodeTracker.get_cache_file', root / "node_cache.json"),
        ('src.gateway.node_tracker.UnifiedNodeTracker.get_cache_file', root / "node_cache.json"),
    ]
    with ExitStack() as stack:
        patched = 0
        for target, value in targets:
            try:
                stack.enter_context(patch(target, return_value=value))
                patched += 1
            except (ImportError, AttributeError, ModuleNotFoundError):
                # An alias that is not importable in this environment cannot
                # be the one writing to the live path either.
                continue
        if not patched:
            raise RuntimeError(
                "node cache isolation patched NOTHING — the suite would write "
                "to the operator's live node_cache.json / rns_nodes.json"
            )
        yield root


#: Modules that resolve an operator data store from ``get_real_user_home()``
#: at MODULE level and WRITE it. Each is patched at its own module attribute
#: (every import alias), which redirects only that module — patching
#: ``utils.paths.get_real_user_home`` itself would break the tests that assert
#: what it returns under sudo, and patching ``MeshAnchorPaths.get_config_dir``
#: (the SSOT classmethod) would break ``test_paths.py``'s pin of it. Isolation
#: belongs at the narrowest layer that still covers every writer.
#: Found by full-tree directory sweep, not by memory — see
#: ``_isolate_operator_data_stores``.
_OPERATOR_STORE_MODULES = (
    "commands.messaging",              # messages.db
    "gateway.message_queue",           # message_queue.db
    "commands.rns",                    # lxmf_storage/ (LXMF ratchets)
    "gateway._rns_bridge_connection",  # lxmf_storage/ (LXMF ratchets)
    "utils.map_data_collector",        # map_nodes.geojson
    # node_history.db — NodeHistoryDB() with no db_path resolves the home
    # through ITS OWN import, so the map_data_collector line above never
    # covered it (2026-11-09, found porting MAP-H H14 before any red run).
    "utils.node_history",
    # mesh_bridge_queues/p2s.db + s2p.db — MeshtasticPresetBridge() resolves
    # the home through ITS OWN import; only per-file fixtures covered it
    # (2026-11-11, found porting MF BR-T #4–#18 before any red run).
    "gateway.mesh_bridge",
    # mqtt_nodeless.json — the operator's saved MQTT settings. Ported from
    # MeshForge's 10-31 gate on 2026-11-01, after the SAME accident repeated
    # here: a red-first run against the OLD TUI save_mqtt_config (it resolves
    # the home through its OWN import) wrote the live file. Every module that
    # resolves that path:
    "monitoring.mqtt_subscriber",      # mqtt_config_dir / load+save_settings
    "launcher_tui.handlers.mqtt",      # load/save_mqtt_config (+ alias below)
    "handlers.mqtt",
)


@pytest.fixture(scope="session", autouse=True)
def _isolate_operator_data_stores(tmp_path_factory):
    """Keep the suite out of the operator's message store, queue, LXMF
    ratchets, map cache and preflight-template directory.

    Sibling of ``_isolate_node_cache_files`` and
    ``_isolate_delivery_counters_db``, found the same way. Measured on
    VolcanoAI 2026-08-05 by sweeping the whole operator tree
    (``~/.config/meshanchor`` + ``~/.local/share/meshanchor`` +
    ``~/.cache/meshanchor``, 1,174 files) across one suite run, with an idle
    CONTROL run of equal length subtracted and md5 used to separate
    "rewritten identically" from real mutation. The control showed ZERO
    self-change — no MeshAnchor daemon runs on that box — so attribution was
    unusually clean. Six artifacts genuinely mutated:

        lxmf_storage/lxmf/ratchets/*.ratchets   LXMF crypto ratchet state
        messages.db                             message store
        message_queue.db                        persistent queue
        delivery_counters.db                    (see the sibling fixture)
        map_nodes.geojson                       map collector cache
        templates/exported_<ts>.json            LITTER — one NEW file per run

    The ratchets are the reason this is a gate and not a note: they are
    per-destination cryptographic state, and corrupting them fails opaquely
    and late.

    ⚠️ ``map_nodes.geojson`` is suite-caused HERE. On MeshForge the same
    filename is written by the live map daemon and is NOT pollution — which
    is exactly why the idle control run is part of the method. Re-run the
    control before trusting this list on a box where MeshAnchor daemons do
    run (meshanchor-server).

    Session-scoped: redirection is idempotent and O(1). The first version of
    the delivery-counters guard on MeshForge was function-scoped and cost
    ~45% of suite wall-clock (6:08 -> 8:54) plus a CANCELLED CI 3.9 job on
    its timeout — and `cancelled` is not `success`, so it read as "3 of 4
    green". Per-test isolation between cases that assert on CONTENT stays the
    job of those files' own fixtures, which patch inside this one and win.
    """
    root = tmp_path_factory.mktemp("operator_home_isolation")
    (root / ".config" / "meshanchor").mkdir(parents=True, exist_ok=True)

    from utils.paths import MeshAnchorPaths, get_real_user_home as _get_real_home
    real_home = _get_real_home()

    def _make_guarded_export(original):
        """Redirect an export that would land in the operator's REAL home.

        Deliberately NOT a blanket redirect. ``get_config_dir()`` is resolved
        at CALL time, so a test that has monkeypatched it to its own tmp dir
        is passed straight through and still asserts what it means to assert
        (``test_export_default_target_uses_meshanchor_config_dir``). Only a
        write that resolves under the real user home is diverted.
        """
        def guarded(live, target_dir=None):
            if target_dir is None:
                resolved = MeshAnchorPaths.get_config_dir() / "templates"
                try:
                    resolved.relative_to(real_home)
                except ValueError:
                    target_dir = resolved      # already isolated by the caller
                else:
                    target_dir = root / ".config" / "meshanchor" / "templates"
            return original(live, target_dir=target_dir)
        return guarded

    with ExitStack() as stack:
        patched = []
        # RNS 1.6 stamps (utils.rns_init): a test that builds a real Reticulum
        # under tmp_path must not leave files in the operator's home.
        for alias in ("utils.paths", "src.utils.paths"):
            try:
                stack.enter_context(patch(
                    f"{alias}.ReticulumPaths.lasting_stamp_dir",
                    return_value=root / ".config" / "meshanchor" / "rns_stamps"))
            except (ImportError, AttributeError, ModuleNotFoundError):
                continue
        for mod in _OPERATOR_STORE_MODULES:
            for alias in (mod, f"src.{mod}"):
                try:
                    stack.enter_context(
                        patch(f"{alias}.get_real_user_home", return_value=root))
                    patched.append(alias)
                except (ImportError, AttributeError, ModuleNotFoundError):
                    continue

        # templates/exported_<ts>.json — LITTER, a NEW file every run by
        # design ("timestamp suffix makes each export unique", so nothing
        # ever overwrites and nothing ever cleans up). 183 had accumulated
        # on VolcanoAI before this line existed.
        #
        # ⚠️ This module does NOT resolve the path through
        # ``get_real_user_home`` the way MeshForge's twin does — it goes
        # through ``MeshAnchorPaths.get_config_dir()`` (line ~431). The
        # MeshForge fixture's ``_OPERATOR_STORE_MODULES`` line ported
        # verbatim would patch a name this module never calls, cover
        # nothing, and still report itself as applied. Verified, not
        # inherited.
        #
        # Wrap the WRITER, not the path. Two earlier shapes were wrong:
        #   - patching ``MeshAnchorPaths.get_config_dir`` globally silences
        #     ``test_paths.py``'s pin of it (trap 4 / honest_failure_modes
        #     #5 — isolation must not disable the SSOT a test exists to
        #     pin);
        #   - rebinding this module's ``MeshAnchorPaths`` to a subclass
        #     that overrides ``get_config_dir`` broke inner-patch-wins,
        #     because a subclass attribute SHADOWS the parent attribute a
        #     test monkeypatches — measured: it failed
        #     ``test_capture_reads_gateway_config``, which redirects the
        #     config dir and writes its own gateway.json. It also
        #     needlessly redirected the module's gateway.json READ; only
        #     the export WRITES litter.
        # The real litter source is ``gateway_preflight._run_export``
        # calling ``export_current_as_template(live)`` with no target_dir
        # — not the two export tests, which are already isolated.
        # Reached under three aliases: sys.path carries src/ AND
        # src/launcher_tui.
        for alias in ("launcher_tui.handlers._gateway_preflight_template",
                      "src.launcher_tui.handlers._gateway_preflight_template",
                      "handlers._gateway_preflight_template"):
            try:
                mod = __import__(alias, fromlist=["export_current_as_template"])
                stack.enter_context(patch(
                    f"{alias}.export_current_as_template",
                    _make_guarded_export(mod.export_current_as_template)))
                patched.append(alias)
            except (ImportError, AttributeError, ModuleNotFoundError):
                continue

        # device_config.yaml — the RADIO config. It does not exist on
        # VolcanoAI today and the sweep never saw it, but the WRITER does
        # (`utils/device_config_store.py`, both `save_device_setting` and
        # `save_device_settings` funnel through `_get_config_path`), so the
        # only thing standing between the suite and a radio-bound file is
        # that no test has called it yet. On MeshForge this was the one file
        # here that could do real-world harm: its header says "Re-applied
        # automatically after meshtasticd restart", and a wrong preset
        # written on a SHORT_TURBO gateway would take it off the air. Gate
        # the chokepoint now rather than after the file appears.
        for alias in ("utils.device_config_store", "src.utils.device_config_store"):
            try:
                stack.enter_context(patch(
                    f"{alias}._get_config_path",
                    return_value=root / ".config" / "meshanchor" / "device_config.yaml"))
                patched.append(alias)
            except (ImportError, AttributeError, ModuleNotFoundError):
                continue

        if not patched:
            raise RuntimeError(
                "operator data-store isolation patched NOTHING — the suite "
                "would write the operator's messages.db / message_queue.db / "
                "LXMF ratchets / map_nodes.geojson / template litter"
            )
        yield root


@pytest.fixture(scope="session", autouse=True)
def _block_radio_egress():
    """Sibling of the DB-isolation gates — and the first that fences the
    ANTENNA rather than the disk.

    Ported from MeshForge 2026-08-09, where a full suite run on a fleet radio
    box transmitted the e2e fixture ``[RNS:abc] retry with bytes`` onto a live
    statewide public channel. The suite reported 10,535 passed while keying
    the air. MeshAnchor shares the bridge lineage and the same fallback chain,
    so it had the same exposure.

    Backstop layer only. The primary layer is ``utils.tx_guard``, wired into
    each send site, which is the ONLY thing that can stop the CLI fallback
    (``meshtastic --host X --sendtext``) because that egress happens in a
    SUBPROCESS this patch cannot see. What this adds is coverage of sites
    nobody guarded — including the meshtastic library's own ``TCPInterface``.

    Deliberately narrow: only the meshtasticd radio ports. A blanket
    "block non-loopback" fixture would NOT have caught the original leak,
    because the radio is ON loopback.
    """
    import socket as _socket

    from utils import tx_guard

    radio_ports = {4403, 9443}
    orig_connect = _socket.socket.connect
    orig_connect_ex = _socket.socket.connect_ex

    def _check(address, probe_idiom):
        if not (isinstance(address, tuple) and len(address) >= 2):
            return
        host, port = address[0], address[1]
        if port not in radio_ports:
            return
        # `connect_ex` returns an errno instead of raising — that IS the
        # reachability-probe idiom, used across this tree to ask "is the radio
        # port open?". Blocking those converts a benign probe into a failure
        # without catching anything: meshtastic's TCPInterface reaches the
        # radio through create_connection -> sock.connect, which stays blocked.
        # A prober that must use plain connect declares tx_guard.probe_connect().
        if probe_idiom or tx_guard.in_probe():
            # Permitted-but-RECORDED: the witness makes this branch auditable
            # (a permission that leaves no artifact cannot be checked — the
            # leg-b audit had to be done by static reading until this line).
            tx_guard.note_probe_permitted(
                host, port,
                kind="connect_ex" if probe_idiom else "probe_connect",
                detail="permitted probe-idiom touch of a radio port",
            )
            return
        tx_guard.assert_tx_allowed(
            host, port, kind="socket_tripwire",
            detail="raw socket connect to a meshtasticd radio port",
        )

    def _connect(self, address):
        _check(address, probe_idiom=False)
        return orig_connect(self, address)

    def _connect_ex(self, address):
        _check(address, probe_idiom=True)
        return orig_connect_ex(self, address)

    _socket.socket.connect = _connect
    _socket.socket.connect_ex = _connect_ex
    try:
        yield
    finally:
        _socket.socket.connect = orig_connect
        _socket.socket.connect_ex = orig_connect_ex


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """The exec fence's witness (hfm #9): name every refused CLI exec.
    Informational only — a refusal is the fence WORKING."""
    try:
        refused = radio_exec_fence.refused()
    except Exception as e:                # a witness that cannot be read SAYS so
        terminalreporter.write_sep(
            "-", f"radio_exec_fence: witness UNREADABLE ({type(e).__name__})")
        return
    if not refused:
        return
    terminalreporter.write_sep(
        "-", f"radio_exec_fence: refused {len(refused)} meshtastic CLI exec(s)")
    seen = []
    for r in refused:
        t = (r.get("test") or "(no test)").split(" ")[0]
        if t not in seen:
            seen.append(t)
    for t in seen[:5]:
        terminalreporter.write_line(f"      {t}")
    if len(seen) > 5:
        terminalreporter.write_line(f"      ... and {len(seen) - 5} more")


@pytest.fixture
def allow_local_radio_tx():
    """Allowlist the local radio for a test whose TRANSPORT IS MOCKED.

    Opt-in, never autouse. Requesting this fixture is a test AUTHOR asserting
    "my socket / subprocess / interface is a double, so permitting this target
    cannot key anything." Do NOT use it to make a red test green: if a test
    fails with ``TransmitBlocked`` and its transport is NOT mocked, the guard
    just found a real leak.
    """
    from utils import tx_guard

    # 4403/9443 = the radio; 1883 = the local broker meshtasticd relays
    # to RF (a downlink inject keys the radio just as toradio does).
    with tx_guard.allow_targets("127.0.0.1:4403", "127.0.0.1:9443",
                                "127.0.0.1:1883"):
        yield


@pytest.fixture
def allow_rns_tx():
    """Allowlist RNS/LXMF egress for a test whose ROUTER/RNS IS MOCKED.

    Opt-in, never autouse. Coarse on/off, because an announce has no
    per-destination target — it floods the whole Reticulum network the process
    is attached to, which on this fleet reaches public transport nodes AND a
    physical RNode on LoRa RF.
    """
    from utils import tx_guard

    with tx_guard.allow_rns_egress():
        yield


@pytest.fixture(scope="session", autouse=True)
def _isolate_delivery_counters_db(tmp_path_factory):
    """Keep delivery-counter writes out of the operator's live DB.

    ``delivery_counters`` is SQLite-backed at
    ``~/.local/share/meshanchor/delivery_counters.db``, and the coupling is
    INDIRECT: a test never names it — it constructs a
    ``PersistentMessageQueue`` or a bridge, and lifecycle events flow
    through. That is why per-file fixtures kept missing it.

    Measured on VolcanoAI 2026-08-05: **queued 46,916 / sent 4,745 /
    confirmed 0** — a 9.9:1 queued:sent ratio with nothing ever confirmed,
    on a box that runs no gateway. A real gateway runs queued ~= sent with
    large confirmed counts, so that whole DB is suite exhaust. MeshForge's
    manager box showed the same signature (9.5:1) and its garbage was
    briefly reasoned about AS fleet evidence before the write schedule gave
    it away.

    ⚠️ MeshForge needed FOUR env seams here; MeshAnchor has exactly ONE
    (``MESHANCHOR_DELIVERY_COUNTERS_DB``). That is a verified absence, not
    an assumption — the other three (``_DELIVERY_SNAPSHOT_STATE``,
    ``_CONTENT_ID_VIEW_STATE``, ``_QUEUE_STATS_STATE``) have no MeshAnchor
    equivalent because the state files behind them do not exist here.
    MeshForge shipped this guard MISSING its fourth seam because
    verification watched only the two files already in mind; the check is a
    full-tree sweep, never a hand-picked list. Re-run the sweep if the
    gateway grows a new state file.

    Suite-wide and autouse on purpose: a gate, not a convention. A file that
    sets the env var itself still wins (both point at tmp dirs), and a test
    that needs the real resolution deletes the var explicitly.
    """
    root = tmp_path_factory.mktemp("delivery_counters_isolation")
    var = "MESHANCHOR_DELIVERY_COUNTERS_DB"
    prior = os.environ.get(var)
    os.environ[var] = str(root / "delivery_counters.db")
    for alias in ("gateway.delivery_counters", "src.gateway.delivery_counters"):
        try:
            __import__(alias)
            sys.modules[alias]._reset_singleton_for_tests()
        except (ImportError, AttributeError, ModuleNotFoundError, KeyError):
            continue
    yield root
    if prior is None:
        os.environ.pop(var, None)
    else:
        os.environ[var] = prior


def pytest_collection_modifyitems(config, items):
    """Auto-skip certain tests in CI environment."""
    if not (CI or MESHANCHOR_CI):
        return

    skip_hardware = pytest.mark.skip(reason="Hardware not available in CI")
    skip_network = pytest.mark.skip(reason="Network tests skipped in CI")

    for item in items:
        # Skip hardware-marked tests
        if "hardware" in item.keywords:
            item.add_marker(skip_hardware)

        # Skip network-marked tests in CI
        if "network" in item.keywords:
            item.add_marker(skip_network)

        # Auto-detect likely hardware tests by name
        test_name = item.name.lower()
        if any(kw in test_name for kw in ['real_device', 'physical', 'actual_hardware']):
            item.add_marker(skip_hardware)


@pytest.fixture
def mock_meshtastic():
    """Mock meshtastic module for tests that don't need real hardware."""
    mock_module = MagicMock()
    mock_interface = MagicMock()
    mock_interface.nodes = {}
    mock_interface.myInfo = MagicMock()
    mock_interface.myInfo.my_node_num = 12345678

    mock_module.serial_interface.SerialInterface.return_value = mock_interface
    mock_module.tcp_interface.TCPInterface.return_value = mock_interface

    with patch.dict('sys.modules', {
        'meshtastic': mock_module,
        'meshtastic.serial_interface': mock_module.serial_interface,
        'meshtastic.tcp_interface': mock_module.tcp_interface,
    }):
        yield mock_module


@pytest.fixture
def mock_rns():
    """Mock RNS module for tests that don't need real Reticulum."""
    mock_module = MagicMock()

    with patch.dict('sys.modules', {
        'RNS': mock_module,
    }):
        yield mock_module


@pytest.fixture
def no_network():
    """Block network access for isolated tests."""
    import socket
    original_socket = socket.socket

    def guarded_socket(*args, **kwargs):
        raise OSError("Network access blocked in test")

    with patch.object(socket, 'socket', guarded_socket):
        yield


# =============================================================================
# TUI Handler Test Infrastructure
# =============================================================================

class FakeDialog:
    """Full-featured dialog stub for handler unit testing.

    Supports programmable return sequences for menu/inputbox/yesno,
    call recording for assertion, and attribute tracking.

    Usage:
        dialog = FakeDialog()
        dialog._menu_returns = ["status", "back"]  # pops from front
        dialog._yesno_returns = [True, False]
        dialog._inputbox_returns = ["localhost"]

        # After handler runs:
        assert dialog.last_msgbox_title == "Service Status"
        assert len(dialog.calls) == 3
    """

    def __init__(self):
        self.calls = []  # [(method, args, kwargs), ...]
        self._menu_returns = []
        self._inputbox_returns = []
        self._yesno_returns = []
        self._radiolist_returns = []
        self._checklist_returns = []
        self.last_msgbox_title = None
        self.last_msgbox_text = None

    def msgbox(self, title, text, **kwargs):
        self.calls.append(('msgbox', (title, text), kwargs))
        self.last_msgbox_title = title
        self.last_msgbox_text = text

    def menu(self, title, text, choices, **kwargs):
        self.calls.append(('menu', (title, text, choices), kwargs))
        if self._menu_returns:
            return self._menu_returns.pop(0)
        return None  # Exits menu loop

    def yesno(self, title, text, **kwargs):
        self.calls.append(('yesno', (title, text), kwargs))
        if self._yesno_returns:
            return self._yesno_returns.pop(0)
        return False

    def inputbox(self, title, text, init="", **kwargs):
        self.calls.append(('inputbox', (title, text), {'init': init, **kwargs}))
        if self._inputbox_returns:
            return self._inputbox_returns.pop(0)
        return init

    def radiolist(self, title, text, choices, **kwargs):
        self.calls.append(('radiolist', (title, text, choices), kwargs))
        if self._radiolist_returns:
            return self._radiolist_returns.pop(0)
        return None

    def checklist(self, title, text, choices, **kwargs):
        self.calls.append(('checklist', (title, text, choices), kwargs))
        if self._checklist_returns:
            return self._checklist_returns.pop(0)
        return []

    def textbox(self, title, text, **kwargs):   # as backend.textbox
        self.calls.append(('textbox', (title, text), kwargs))
        self.last_textbox_text = text

    def gauge(self, text, percent, **kwargs):
        self.calls.append(('gauge', (text, percent), kwargs))

    def set_status_bar(self, bar):
        self.calls.append(('set_status_bar', (bar,), {}))


def make_handler_context(**overrides):
    """Factory for TUIContext with test defaults.

    Accepts any TUIContext field as a keyword override.

    Usage:
        ctx = make_handler_context()
        ctx = make_handler_context(feature_flags={"maps": True})
        ctx = make_handler_context(dialog=custom_dialog)
    """
    from handler_protocol import TUIContext
    defaults = dict(
        dialog=FakeDialog(),
        feature_flags={},
    )
    defaults.update(overrides)
    return TUIContext(**defaults)


@pytest.fixture(scope="session", autouse=True)
def _pin_rns_client_measurement():
    """hold_rns_clients() MEASURES which live units load RNS (2026-10-02).
    Unpinned, every test that calls it probes THIS host's running processes
    — ~3 s each and a verdict that depends on where the suite runs. Pin the
    measurement to Unobservable so callers exercise the curated-floor path
    deterministically; the measurement's own tests use
    ``_measure_rns_clients_impl`` with mocked inputs."""
    from utils.observation import Unobservable as _Unobs
    stub = lambda *a, **k: _Unobs("measurement pinned off in tests (conftest)")  # noqa: E731
    patched = []
    with ExitStack() as stack:
        for alias in ("utils.rnsd_restart_order", "src.utils.rnsd_restart_order"):
            try:
                stack.enter_context(patch(f"{alias}.measure_rns_clients", stub))
                patched.append(alias)
            except (ImportError, AttributeError, ModuleNotFoundError):
                continue
        if not patched:
            raise RuntimeError("rns client measurement pin patched NOTHING — "
                               "tests would probe this host's live processes")
        yield


@pytest.fixture(autouse=True)
def _release_leftover_wal_anchors():
    """Close any WAL anchor a test left held (seam 12-13, Fable r1 F2: 46
    anchors / 196 fds left by tests that build a bridge or store and never stop
    it). Module-global like the memos above; without this one test's anchor
    flips a later test's synchronous to FULL and pins deleted tmp files. The
    seam's own tests assert no-leak on their paths BEFORE this runs."""
    yield
    try:
        from utils import db_helpers
    except ImportError:
        return
    with db_helpers._anchor_lock:
        left = list(db_helpers._anchors.values())
        db_helpers._anchors.clear()
    for conn, _count in left:
        try:
            conn.close()
        except Exception:
            pass
