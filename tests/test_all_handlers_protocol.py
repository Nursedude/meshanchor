"""
Comprehensive Handler Protocol Compliance Tests

Tests ALL handler classes registered via get_all_handlers() for:
1. CommandHandler protocol compliance
2. Unique handler_id across the registry
3. Valid menu_items() format (3-tuple with tag, desc, flag)
4. set_context() works correctly
5. All menu_items tags are dispatchable via execute()
6. Full registry dispatch integration

Covers Batches 2-10 (Batch 1/pilot tested in test_phase1_handlers.py).
"""

import os
import sys
from unittest.mock import MagicMock

import pytest

# Ensure src and launcher_tui directories are importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from handler_protocol import BaseHandler, CommandHandler, TUIContext
from handler_registry import HandlerRegistry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_BROWSER_BINARIES = frozenset({
    "xdg-open", "sensible-browser", "x-www-browser", "www-browser",
    "lynx", "w3m", "links", "elinks",
    "chromium", "chromium-browser", "google-chrome", "firefox", "firefox-esr",
})


def _browser_in_argv(argv):
    """The browser binary an argv would launch, or None.

    Looks past wrappers (``sudo -u pi xdg-open URL``) by checking every
    element's basename, so a privilege-dropping launch is caught too.
    """
    if isinstance(argv, (str, bytes)):
        argv = [argv]
    for part in argv or ():
        name = os.path.basename(os.fsdecode(part)) if isinstance(part, (str, bytes)) else ""
        if name in _BROWSER_BINARIES:
            return name
    return None


@pytest.fixture
def no_desktop(monkeypatch):
    """Nothing a handler does may open on the operator's desktop.

    Three doors, all shut: no DISPLAY/WAYLAND_DISPLAY to inherit; the
    ``webbrowser`` API refuses (returns False); and any subprocess whose argv
    names a browser binary (xdg-open, lynx, chromium, ...) raises
    FileNotFoundError before it spawns. Shutting only DISPLAY is not enough:
    topology then falls back to ``lynx`` with a 300 s timeout.

    Yields the list of refused launches (name, argv) -- the witness of which
    handlers tried.
    """
    import subprocess
    import webbrowser

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    refused = []

    def _refuse_api(name):
        def refuse(url, *a, **k):
            refused.append((f"webbrowser.{name}", [url]))
            return False
        return refuse

    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, _refuse_api(name))

    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **k):
            browser = _browser_in_argv(args)
            if browser:
                refused.append((browser, list(args) if not isinstance(args, (str, bytes)) else [args]))
                raise FileNotFoundError(2, f"[no_desktop] refused browser launch: {browser}")
            super().__init__(args, *a, **k)

    # subprocess.run/call/check_output all resolve Popen from the module.
    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    yield refused


def test_no_desktop_shuts_every_door(no_desktop):
    """Pin the guard itself: each launch path is refused and witnessed."""
    import subprocess
    import webbrowser

    assert "DISPLAY" not in os.environ
    assert "WAYLAND_DISPLAY" not in os.environ
    assert webbrowser.open("http://127.0.0.1:8080") is False
    with pytest.raises(FileNotFoundError):
        subprocess.run(["sudo", "-u", "pi", "xdg-open", "http://x"], timeout=5)
    with pytest.raises(FileNotFoundError):
        subprocess.Popen(["/usr/bin/lynx", "/tmp/x.html"])
    assert [b for b, _ in no_desktop] == ["webbrowser.open", "xdg-open", "lynx"]
    # A non-browser command still runs.
    assert subprocess.run(["true"], timeout=5).returncode == 0


class FakeDialog:
    """Minimal dialog stub for testing handler dispatch."""

    def __init__(self):
        self.last_msgbox_title = None
        self.last_msgbox_text = None
        self._menu_return = None

    def msgbox(self, title, text, **kwargs):
        self.last_msgbox_title = title
        self.last_msgbox_text = text

    def menu(self, title, text, choices, **kwargs):
        return self._menu_return

    def yesno(self, title, text):
        return False

    def inputbox(self, title, text, default=""):
        return default

    def radiolist(self, title, text, choices):
        return None

    def checklist(self, title, text, choices):
        return []

    def textbox(self, path, **kwargs):
        pass

    def gauge(self, text, percent, **kwargs):
        pass

    def set_status_bar(self, bar):
        pass


def _make_context(**overrides) -> TUIContext:
    defaults = dict(
        dialog=FakeDialog(),
        feature_flags={},
    )
    defaults.update(overrides)
    return TUIContext(**defaults)


def _get_handler_classes():
    """Get all handler classes for parametrized tests."""
    from handlers import get_all_handlers
    return get_all_handlers()


# ---------------------------------------------------------------------------
# Protocol Compliance Tests (all handlers)
# ---------------------------------------------------------------------------

class TestAllHandlersProtocol:
    """Verify every handler satisfies the CommandHandler protocol."""

    @pytest.fixture(params=_get_handler_classes(), ids=lambda cls: cls.__name__)
    def handler_cls(self, request):
        return request.param

    def test_is_command_handler(self, handler_cls):
        """Handler must implement CommandHandler protocol."""
        h = handler_cls()
        assert isinstance(h, CommandHandler), (
            f"{handler_cls.__name__} does not satisfy CommandHandler protocol"
        )

    def test_has_handler_id(self, handler_cls):
        """handler_id must be a non-empty string."""
        h = handler_cls()
        assert isinstance(h.handler_id, str) and h.handler_id, (
            f"{handler_cls.__name__}.handler_id is empty or not a string"
        )

    def test_has_menu_section(self, handler_cls):
        """menu_section must be a non-empty string."""
        h = handler_cls()
        assert isinstance(h.menu_section, str) and h.menu_section, (
            f"{handler_cls.__name__}.menu_section is empty or not a string"
        )

    def test_menu_items_format(self, handler_cls):
        """menu_items() must return list of (tag, desc, flag) tuples."""
        h = handler_cls()
        items = h.menu_items()
        assert isinstance(items, list), (
            f"{handler_cls.__name__}.menu_items() must return a list"
        )
        for item in items:
            assert len(item) == 3, (
                f"{handler_cls.__name__}.menu_items() item must be 3-tuple, got {item}"
            )
            tag, desc, flag = item
            assert isinstance(tag, str), f"tag must be str, got {type(tag)}"
            assert isinstance(desc, str), f"desc must be str, got {type(desc)}"
            assert flag is None or isinstance(flag, str), (
                f"flag must be None or str, got {type(flag)}"
            )

    def test_set_context(self, handler_cls):
        """set_context() must store TUIContext on the handler."""
        h = handler_cls()
        ctx = _make_context()
        h.set_context(ctx)
        assert h.ctx is ctx, (
            f"{handler_cls.__name__}.set_context() did not store context"
        )

    def test_extends_base_handler(self, handler_cls):
        """Handler should extend BaseHandler."""
        h = handler_cls()
        assert isinstance(h, BaseHandler), (
            f"{handler_cls.__name__} should extend BaseHandler"
        )


# ---------------------------------------------------------------------------
# Uniqueness Tests
# ---------------------------------------------------------------------------

class TestHandlerUniqueness:
    """Verify handler IDs and tags are unique."""

    def test_handler_ids_unique(self):
        """All handler IDs must be unique across the entire registry."""
        classes = _get_handler_classes()
        ids = [cls().handler_id for cls in classes]
        duplicates = [hid for hid in ids if ids.count(hid) > 1]
        assert len(ids) == len(set(ids)), (
            f"Duplicate handler_ids found: {set(duplicates)}"
        )

    def test_no_duplicate_tags_in_section(self):
        """No two handlers should register the same tag in the same section."""
        classes = _get_handler_classes()
        seen = {}  # (section, tag) -> handler_id
        for cls in classes:
            h = cls()
            for tag, _, _ in h.menu_items():
                key = (h.menu_section, tag)
                if key in seen:
                    pytest.fail(
                        f"Duplicate tag {tag!r} in section {h.menu_section!r}: "
                        f"{seen[key]} and {h.handler_id}"
                    )
                seen[key] = h.handler_id


class TestNoOrphanHandlerModules:
    """Every handler module on disk must be registered.

    ``get_all_handlers()`` is a hand-maintained batch list — the one wiring
    step nothing else verifies. A new ``handlers/foo.py`` that defines a
    ``*Handler`` class but never gets a batch entry is silently unreachable
    from the TUI (the #79 deploy-gap class, TUI form). This walks the
    handlers/ directory and fails on any such orphan.
    """

    # Modules allowed to define a *Handler class without being registered
    # (e.g. abstract bases). Keep empty unless a module is deliberately
    # registration-exempt — and say why here when adding one.
    EXEMPT_MODULES: set = set()

    def test_every_handler_module_is_registered(self):
        import ast
        from pathlib import Path

        handlers_dir = (
            Path(__file__).parent.parent / "src" / "launcher_tui" / "handlers"
        )
        registered_modules = {
            cls.__module__.rsplit(".", 1)[-1] for cls in _get_handler_classes()
        }

        orphans = []
        for path in sorted(handlers_dir.glob("*.py")):
            module = path.stem
            if (module == "__init__" or module.startswith("_")
                    or module in registered_modules
                    or module in self.EXEMPT_MODULES):
                continue
            tree = ast.parse(path.read_text())
            handler_classes = [
                node.name for node in ast.walk(tree)
                if isinstance(node, ast.ClassDef)
                and node.name.endswith("Handler")
            ]
            if handler_classes:
                orphans.append(f"{module} (defines {', '.join(handler_classes)})")

        assert not orphans, (
            "Handler module(s) on disk but missing from get_all_handlers() — "
            "unreachable from the TUI. Add a batch entry in "
            f"handlers/__init__.py or EXEMPT_MODULES (with a reason): {orphans}"
        )


# ---------------------------------------------------------------------------
# Registry Integration Tests
# ---------------------------------------------------------------------------

class TestFullRegistryIntegration:
    """Test full registry creation and dispatch."""

    @pytest.fixture
    def registry(self):
        ctx = _make_context()
        reg = HandlerRegistry(ctx)
        # The cross-section aliases ride along so every alias tag is
        # dispatch-exercised here too (review 2026-09-17 #6).
        import main as _tui_main
        _declare = _tui_main.MeshAnchorLauncher._declare_cross_section_rows
        for cls in _get_handler_classes():
            reg.register(cls())
        _declare(reg)
        return reg

    def test_all_handlers_registered(self, registry):
        """Every handler class should be in the registry."""
        expected = len(_get_handler_classes())
        assert registry.handler_count == expected, (
            f"Expected {expected} handlers, got {registry.handler_count}"
        )

    def test_all_sections_have_items(self, registry):
        """Every section should have at least one menu item."""
        for section in registry.section_names:
            items = registry.get_menu_items(section)
            assert len(items) > 0, (
                f"Section {section!r} has no menu items"
            )

    def test_all_tags_dispatch(self, registry, no_network, no_desktop):
        """Every registered tag should dispatch successfully.

        ``no_network`` makes this hermetic. Dispatch actually RUNS each
        handler's ``execute()`` (wrapped in ``safe_call``), and some of those
        paths open sockets — this suite has been observed reaching
        ``127.0.0.1:4403`` (a meshtasticd radio port) from inside this very
        test, where only ``tx_guard`` stood between the harness and a real
        radio. A blocked connect normally fails fast, but a reachable-but-slow
        peer lets ``socket.connect`` hang past pytest-timeout, and the thread
        timeout method then kills the whole session — which surfaces as a bare
        "exit code 1" with no test summary at all.

        Blocking ``socket.socket`` turns any such attempt into an instant
        OSError that ``safe_call`` catches, so dispatch still returns True: the
        routing assertion this test exists for is unchanged, just no longer at
        the mercy of the network.

        Ported from MeshForge 2026-09-04, which added this guard on 2026-06-16
        after the same flake reddened its suite. MeshAnchor defined the
        ``no_network`` fixture (conftest.py) and then used it NOWHERE — a
        fixture with no consumer, which is why the guard never applied here.

        NOT covered by this fixture: handlers that shell out to a CHILD
        process (``DiagnosticsHandler`` runs ``src/cli/diagnose.py`` via
        ``subprocess.run``). Patching ``socket.socket`` cannot reach another
        interpreter, so that path can still block on a slow box. Left as a
        separate finding rather than papered over here.

        ``no_desktop`` (2026-11-26): dispatch inherited the session's
        DISPLAY, and a handler's open-in-browser launched a REAL Chromium on
        the operator's desktop that outlived pytest (the suite unit then sat
        'deactivating' until systemd SIGKILLed it).
        """
        import subprocess
        from unittest.mock import patch

        from tests import radio_exec_fence

        real_run = subprocess.run

        def _cli_absent(args, *a, **k):
            # 2026-12-08: the exec fence caught this test running a REAL
            # `meshtastic --host localhost --info` (dashboard Data Path Check)
            # — a PhoneAPI client on the live radio, every MA suite run on a
            # radio box. Dispatch now sees what CI sees: no CLI installed.
            # Same predicate as the fence (one seam); anything it misses still
            # hits the fence at Popen and fails this test loudly.
            if radio_exec_fence.is_meshtastic_exec(args, k.get("executable"),
                                                   k.get("shell", False)):
                raise FileNotFoundError(2, "meshtastic CLI absent (hermetic dispatch)")
            return real_run(args, *a, **k)

        with patch("subprocess.run", _cli_absent):
            for section in registry.section_names:
                for tag, _ in registry.get_menu_items(section):
                    result = registry.dispatch(section, tag)
                    assert result is True, (
                        f"Dispatch failed: section={section!r}, tag={tag!r}"
                    )


# ---------------------------------------------------------------------------
# Batch 10 Specific Tests (new handlers from QA cleanup)
# ---------------------------------------------------------------------------

class TestAboutHandler:
    """Tests for the About menu handler."""

    @pytest.fixture
    def handler(self):
        from handlers.about import AboutHandler
        h = AboutHandler()
        h.set_context(_make_context())
        return h

    def test_handler_id(self, handler):
        assert handler.handler_id == "about"

    def test_menu_section(self, handler):
        assert handler.menu_section == "about"

    def test_menu_items_tags(self, handler):
        tags = [tag for tag, _, _ in handler.menu_items()]
        assert "version" in tags
        assert "changelog" in tags
        assert "sysinfo" in tags
        assert "deps" in tags
        assert "help" in tags

    def test_execute_version(self, handler):
        """execute('version') should call _show_version via safe_call."""
        handler.execute("version")
        assert handler.ctx.dialog.last_msgbox_title == "About MeshAnchor"


class TestDaemonHandler:
    """Tests for the Daemon mode handler."""

    @pytest.fixture
    def handler(self):
        from handlers.daemon import DaemonHandler
        h = DaemonHandler()
        h.set_context(_make_context())
        return h

    def test_handler_id(self, handler):
        assert handler.handler_id == "daemon"

    def test_menu_section(self, handler):
        assert handler.menu_section == "system"

    def test_menu_items_tag(self, handler):
        tags = [tag for tag, _, _ in handler.menu_items()]
        assert "daemon" in tags


class TestRebootHandler:
    """Tests for the Reboot/Shutdown handler."""

    @pytest.fixture
    def handler(self):
        from handlers.reboot import RebootHandler
        h = RebootHandler()
        h.set_context(_make_context())
        return h

    def test_handler_id(self, handler):
        assert handler.handler_id == "reboot"

    def test_menu_section(self, handler):
        assert handler.menu_section == "system"

    def test_menu_items_tag(self, handler):
        tags = [tag for tag, _, _ in handler.menu_items()]
        assert "reboot" in tags


class TestDiagnosticsHandler:
    """Tests for the CLI diagnostics handler."""

    @pytest.fixture
    def handler(self):
        from handlers.diagnostics import DiagnosticsHandler
        h = DiagnosticsHandler()
        h.set_context(_make_context())
        return h

    def test_handler_id(self, handler):
        assert handler.handler_id == "diagnostics"

    def test_menu_section(self, handler):
        assert handler.menu_section == "system"

    def test_menu_items_tags(self, handler):
        tags = [tag for tag, _, _ in handler.menu_items()]
        assert "diagnose" in tags
        assert "status" in tags


class TestConfigAPIHandler:
    """Tests for the Config API Server handler."""

    @pytest.fixture
    def handler(self):
        from handlers.config_api import ConfigAPIHandler
        h = ConfigAPIHandler()
        h.set_context(_make_context())
        return h

    def test_handler_id(self, handler):
        assert handler.handler_id == "config_api"

    def test_menu_section(self, handler):
        assert handler.menu_section == "configuration"

    def test_menu_items_tag(self, handler):
        tags = [tag for tag, _, _ in handler.menu_items()]
        assert "config-api" in tags

    def test_has_lifecycle_methods(self, handler):
        """ConfigAPIHandler should implement lifecycle hooks."""
        assert hasattr(handler, 'on_startup')
        assert hasattr(handler, 'on_shutdown')
        assert callable(handler.on_startup)
        assert callable(handler.on_shutdown)

    def test_server_initially_none(self, handler):
        assert handler._server is None
