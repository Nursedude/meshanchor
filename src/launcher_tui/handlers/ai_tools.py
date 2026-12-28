"""
AI Tools Handler — Maps, coverage, diagnostics, knowledge base, Claude assistant.

Converted from ai_tools_mixin.py as part of the mixin-to-registry migration (Batch 8).

Provides:
- Live NOC Map (open in browser + HTTP server + auto-start)
- Coverage Map generation (all sources, meshtasticd, MQTT, file)
- Node density heatmap
- Offline tile caching
- Intelligent diagnostics (rule-based symptom analysis)
- Knowledge base queries
- Claude Assistant (Standalone + PRO)

Implements LifecycleHandler for on_startup (auto-start map server).
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

from handler_protocol import BaseHandler
from utils._map_source_gaps import unread_sources
from utils.safe_import import safe_import

# --- Optional dependencies (safe_import returns (*attrs, available_bool)) ---
diagnose, Category, Severity, _HAS_DIAGNOSTICS = safe_import(
    'utils.diagnostic_engine', 'diagnose', 'Category', 'Severity'
)
get_knowledge_base, _HAS_KNOWLEDGE = safe_import(
    'utils.knowledge_base', 'get_knowledge_base'
)
ClaudeAssistant, _HAS_ASSISTANT = safe_import(
    'utils.claude_assistant', 'ClaudeAssistant'
)
#: Coverage-map choice -> (the collector's `source_origin` tag, network, the
#: sources whose failure leaves nodes out). local_radio is also the MeshCore radio.
_COVERAGE_SOURCES = {
    "meshtasticd": ("local_radio", "meshtastic", ("meshtasticd",)),
    "mqtt": ("mqtt_local", None, ("mqtt", "mqtt_nodes")),
    "rns": ("rns_path_table", None, ("rns",)),
}


def _load_map_data_collector():
    """Deferred import: utils.map_data_service transitively pulls the RNS +
    meshtastic collector stack (~680 ms, ~680 modules — the single largest
    TUI startup cost when this lived at module level). The cost belongs to
    the map menus, not the launcher. Returns the class, or None when the
    map stack is missing.
    """
    try:
        from utils.map_data_service import MapDataCollector
        return MapDataCollector
    except ImportError:
        return None
TileCache, HAWAII_BOUNDS, _HAS_TILE_CACHE = safe_import(
    'utils.tile_cache', 'TileCache', 'HAWAII_BOUNDS'
)

# Import service helpers for privileged systemctl calls
from utils.service_check import _sudo_cmd, is_service_unit_installed, start_service

MAP_SERVER_SERVICE = "meshanchor-map"

logger = logging.getLogger(__name__)


class AIToolsHandler(BaseHandler):
    """TUI handler for maps, coverage, diagnostics, knowledge base, and Claude assistant."""

    handler_id = "ai_tools"
    menu_section = "maps_viz"
    _map_start_refused = ""   # why systemd refused the last start, if it did

    def menu_items(self):
        return [
            ("livemap",   "Live NOC Map        Real-time browser view", None),
            ("coverage",  "Coverage Map        Generate coverage map",  None),
            ("heatmap",   "Heatmap             Node density heatmap",   None),
            ("tiles",     "Offline Tiles       Cache map tiles",        None),
            ("ai",        "AI Diagnostics      Knowledge base, assistant", None),
        ]

    def execute(self, action):
        dispatch = {
            "livemap": ("Live NOC Map", self._open_live_map),
            "coverage": ("Coverage Map", self._generate_coverage_map),
            "heatmap": ("Heatmap", self._generate_heatmap),
            "tiles": ("Offline Tile Cache", self._tile_cache_menu),
            "ai": ("AI Diagnostics", self._ai_tools_menu),
        }
        entry = dispatch.get(action)
        if entry:
            self.ctx.safe_call(*entry)
        else:
            self.ctx.notify_unwired(action, "AIToolsHandler.execute")

    # -- Lifecycle hooks (LifecycleHandler protocol) --

    def on_startup(self):
        """Start map server on TUI launch if user has enabled auto-open."""
        self._maybe_auto_start_map()

    # =========================================================================
    # AI Tools sub-menu
    # =========================================================================

    def _ai_tools_menu(self):
        """Maps and coverage tools menu."""
        choices = [
            ("livemap", "Live Network Map"),
            ("coverage", "Generate Coverage Map (All Sources)"),
            ("diagnose", "Intelligent Diagnostics"),
            ("knowledge", "Knowledge Base Query"),
            ("assistant", "Claude Assistant"),
            ("back", "Back"),
        ]

        while True:
            choice = self.ctx.dialog.menu(
                "Maps & Coverage",
                "Network mapping and analysis tools:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "livemap": ("Live Network Map", self._open_live_map),
                "diagnose": ("Intelligent Diagnostics", self._intelligent_diagnostics),
                "knowledge": ("Knowledge Base Query", self._knowledge_base_query),
                "assistant": ("Claude Assistant", self._claude_assistant),
                "coverage": ("Coverage Map", self._generate_coverage_map),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "AIToolsHandler._ai_tools_menu")

    # =========================================================================
    # Map auto-start (LifecycleHandler)
    # =========================================================================

    def _maybe_auto_start_map(self):
        """Start map server on TUI launch if user has enabled auto-open.

        Prefers systemd service (meshanchor-map) for reliability.
        Falls back to in-process server if systemd unavailable.
        """
        settings_file = self._get_map_settings_file()
        if not settings_file.exists():
            return

        try:
            with open(settings_file) as f:
                settings = json.load(f)
        except (json.JSONDecodeError, OSError):
            return

        if not settings.get("auto_open_map", False):
            return

        # Check if server already running
        from utils.service_check import check_port
        port = self._map_port()
        if check_port(port, timeout=1):
            return

        # An installed unit owns the port. Never a second server beside it: that
        # one would hold the port against the unit's own restarts, or stand in
        # for a service someone switched off (MeshForge, 2026-04-22).
        if is_service_unit_installed(MAP_SERVER_SERVICE):
            self._try_start_map_service(polls=5)
            return

        # Fall back to in-process server (non-systemd environments)
        # Suppress console output to prevent TUI corruption, keep file logging
        try:
            from contextlib import redirect_stdout, redirect_stderr
            from io import StringIO

            root_logger = logging.getLogger()
            old_handler_levels = []
            for handler in root_logger.handlers:
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                    old_handler_levels.append((handler, handler.level))
                    handler.setLevel(logging.CRITICAL + 1)

            try:
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    from utils.map_data_service import MapServer
                    server = MapServer(port=port)
                    server.start_background()
            finally:
                for handler, level in old_handler_levels:
                    handler.setLevel(level)

            self._map_server = server
        except Exception as e:
            logger.warning("Map server auto-start failed: %s", e)

    def _get_map_settings_file(self) -> Path:
        """Get the map settings file path."""
        from utils.paths import get_real_user_home
        config_dir = get_real_user_home() / ".config" / "meshanchor"
        config_dir.mkdir(parents=True, exist_ok=True)
        return config_dir / "map_settings.json"

    # =========================================================================
    # Live Map
    # =========================================================================

    def _open_live_map(self):
        """Open the live network map with real node data."""
        while True:
            # Check current auto-open setting (refresh each loop)
            auto_enabled = False
            settings_file = self._get_map_settings_file()
            if settings_file.exists():
                try:
                    with open(settings_file) as f:
                        auto_enabled = json.load(f).get("auto_open_map", False)
                except (json.JSONDecodeError, OSError):
                    pass

            auto_label = "ON" if auto_enabled else "OFF"
            choices = [
                ("browser", "Open map in browser"),
                ("server", "Start map server (live updates)"),
                ("autostart", f"Auto-open on launch [{auto_label}]"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Live Network Map",
                "Select map mode:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "browser": ("Open Map in Browser", self._open_live_map_browser),
                "server": ("Map Server", self._start_map_server),
                "autostart": ("Toggle Auto-open", self._toggle_auto_map),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "AIToolsHandler._open_live_map")

    def _map_port(self) -> int:
        """The port the map answers on, read from the installed unit.

        The shipped unit serves 5002 (beside a MeshForge map on 5000), a
        dedicated box 5000. No unit, or none named: the server's default.
        """
        try:
            r = subprocess.run(
                ['systemctl', 'show', MAP_SERVER_SERVICE, '-p', 'ExecStart', '--value'],
                capture_output=True, text=True, timeout=5)
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("Map port unreadable, using 5000: %s", e)
            return 5000
        ports = set(re.findall(r"(?<!\S)(?:--port|-p)[ =](\d+)", r.stdout))
        return int(ports.pop()) if len(ports) == 1 else 5000

    def _map_lan_urls(self) -> list:
        """Map addresses that ANSWER on this box's network addresses.

        Probed, not listed: a server bound to loopback answers on none of
        them, and an address that does not open is worse than no address.
        """
        from utils.map_data_service import get_all_ips
        from utils.service_check import check_port
        port = self._map_port()
        return [f"http://{ip}:{port}" for ip in get_all_ips()
                if ":" not in ip and not ip.startswith("127.")
                and check_port(port, host=ip, timeout=1)]

    def _map_access_text(self) -> str:
        """Where the map can be opened from, in words."""
        urls = self._map_lan_urls()
        if urls:
            return ("From a phone, tablet or another computer on this network:\n"
                    + "\n".join(f"  {u}" for u in urls))
        return ("The map server answers only on this box itself,\n"
                "not to other devices on the network.")

    def _open_live_map_browser(self):
        """Open the map server's own page; offer to start a stopped server."""
        from utils.service_check import check_port

        port = self._map_port()
        if not check_port(port, host='127.0.0.1', timeout=1):
            if not self.ctx.dialog.yesno(
                "Map Server Stopped",
                "The map is served by this box, and its server is not running.\n\n"
                "Start it now?"
            ):
                return
            self._start_map_server()      # says itself how it went
            if not check_port(port, host='127.0.0.1', timeout=1):
                return

        others = self._map_access_text()
        if self._is_headless():
            self.ctx.dialog.msgbox(
                "Live Map", f"This session has no screen to show a map on.\n\n{others}")
            return
        self.ctx.dialog.msgbox("Live Map", f"Opening the map in your browser.\n\n{others}")
        self._open_in_browser(f"http://127.0.0.1:{port}/")

    def _is_headless(self) -> bool:
        """Check if running without a display (headless/SSH)."""
        display = os.environ.get('DISPLAY')
        wayland = os.environ.get('WAYLAND_DISPLAY')
        ssh = os.environ.get('SSH_CONNECTION')
        return (not display and not wayland) or bool(ssh)

    def _start_map_server(self):
        """Start the map HTTP server for live-updating browser access.

        Prefers systemd service (meshanchor-map) for reliability.
        Falls back to in-process server if systemd unavailable.
        """
        port = self._map_port()

        from utils.service_check import check_port, check_systemd_service, enable_service
        if check_port(port, host='127.0.0.1', timeout=1):
            self.ctx.dialog.msgbox(
                "Map Server",
                f"Map server already running!\n\n"
                f"{self._map_access_text()}\n\n"
                f"Service: {self._get_map_service_status()}\n\n"
                "The map refreshes itself every 30 seconds."
            )
            return

        # If the systemd unit is installed, IT owns the port — never fall back to
        # an in-process server: its bind would collide with systemd's
        # Restart=always loop, or stand in for a service switched off on purpose.
        if is_service_unit_installed(MAP_SERVER_SERVICE):
            now_on = ""
            if not check_systemd_service(MAP_SERVER_SERVICE)[1]:
                if not self.ctx.dialog.yesno(
                    "Map Service Is Switched Off",
                    "The map service is installed on this box but switched off,\n"
                    "perhaps on purpose. Nothing has been started.\n\n"
                    "Switch it on, now and at every boot?",
                    default_no=True,
                ):
                    return
                ok, why = enable_service(MAP_SERVER_SERVICE)
                if not ok:
                    self.ctx.dialog.msgbox(
                        "Map Service", f"It could not be switched on:\n\n{why}")
                    return
                now_on = "\n\nIt is now switched on and will start at every boot."
            self._map_start_refused = ""
            self.ctx.dialog.infobox("Starting", "Starting the map server...")
            if self._try_start_map_service(polls=20):
                self.ctx.dialog.msgbox(
                    "Map Server Started",
                    f"Map server running as system service!\n\n"
                    f"{self._map_access_text()}\n\n"
                    "It keeps running after you leave this app." + now_on
                )
                return
            if self._map_start_refused:
                self.ctx.dialog.msgbox(
                    "Map Server Not Started",
                    f"{MAP_SERVER_SERVICE} could not be started:\n\n"
                    f"{self._map_start_refused}{now_on}"
                )
                return
            self.ctx.dialog.msgbox(
                "Map Server Not Answering",
                f"{MAP_SERVER_SERVICE} was asked to start, but the map does not\n"
                "answer yet. A slow box can need a minute or two: try again\n"
                "shortly.\n\n"
                "Its log: journalctl -u meshanchor-map -n 50" + now_on
            )
            return

        # Fall back to in-process server
        try:
            from contextlib import redirect_stdout, redirect_stderr
            from io import StringIO

            captured_out = StringIO()
            captured_err = StringIO()

            root_logger = logging.getLogger()
            old_handler_levels = []
            for handler in root_logger.handlers:
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                    old_handler_levels.append((handler, handler.level))
                    handler.setLevel(logging.CRITICAL + 1)

            try:
                with redirect_stdout(captured_out), redirect_stderr(captured_err):
                    from utils.map_data_service import MapServer

                    server = MapServer(port=port)  # Binds to 0.0.0.0
                    server.start_background()

                    time.sleep(0.1)
            finally:
                for handler, level in old_handler_levels:
                    handler.setLevel(level)

            self._map_server = server

            msg = (
                f"Live map server running (in-process)!\n\n"
                f"{self._map_access_text()}\n\n"
                "The map refreshes itself every 30 seconds.\n"
                "Server runs until MeshAnchor exits.\n\n"
                "Tip: Install meshanchor-map service for\n"
                "persistent operation."
            )
            self.ctx.dialog.msgbox("Map Server Started", msg)

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to start map server: {e}")

    def _try_start_map_service(self, polls: int = 6) -> bool:
        """Start the map unit and wait for its port; False if it is switched off."""
        from utils.service_check import check_port, check_systemd_service
        try:
            if not check_systemd_service(MAP_SERVER_SERVICE)[1]:
                return False
            ok, why = start_service(MAP_SERVER_SERVICE)
            if not ok:
                self._map_start_refused = why
                return False
            port = self._map_port()
            for _ in range(polls):
                time.sleep(0.5)
                if check_port(port, timeout=1):
                    return True
            return False
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("Map service start failed: %s", e)
            return False

    def _get_map_service_status(self) -> str:
        """Get map server service status for display."""
        try:
            # Raw is-active (allowlisted in TestServiceCheckContract): the
            # returncode distinguishes the in-process-TUI case from a systemd
            # unit — check_service() doesn't expose that.
            result = subprocess.run(
                ['systemctl', 'is-active', 'meshanchor-map'],
                capture_output=True, text=True, timeout=5
            )
            status = result.stdout.strip()
            if status == "active":
                return "systemd service (active)"
            elif result.returncode != 0:
                return "in-process (TUI)"
            return f"systemd ({status})"
        except (subprocess.SubprocessError, OSError) as e:
            logger.debug("Map service status check failed: %s", e)
            return "in-process (TUI)"

    def _toggle_auto_map(self):
        """Toggle the auto-open map on launch setting."""
        settings_file = self._get_map_settings_file()
        settings = {}

        if settings_file.exists():
            try:
                with open(settings_file) as f:
                    settings = json.load(f)
            except (json.JSONDecodeError, OSError):
                pass

        current = settings.get("auto_open_map", False)
        settings["auto_open_map"] = not current

        try:
            with open(settings_file, 'w') as f:
                json.dump(settings, f, indent=2)

            state = "ENABLED" if settings["auto_open_map"] else "DISABLED"
            msg = (
                f"Auto-open map: {state}\n\n"
            )
            if settings["auto_open_map"]:
                # The setting above is already saved — an unimportable map
                # stack must not raise past the OSError handler and misreport
                # the committed toggle as failed (#74 class).
                try:
                    from utils.map_data_service import get_all_ips
                    ips = get_all_ips()
                    urls = ", ".join(f"http://{ip}:{self._map_port()}" for ip in ips[:2])
                    if len(ips) > 2:
                        urls += ", ..."
                except ImportError:
                    urls = "http://<this-box>:5000 (map stack not installed yet)"
                msg += (
                    "The map server will start automatically\n"
                    "when MeshAnchor launches.\n\n"
                    f"Access at: {urls}"
                )
            else:
                msg += "Map server will not start automatically."

            self.ctx.dialog.msgbox("Map Settings", msg)
        except OSError as e:
            self.ctx.dialog.msgbox("Error", f"Failed to save setting: {e}")

        # Return to caller — _open_live_map loop will re-show menu

    # =========================================================================
    # Intelligent Diagnostics
    # =========================================================================

    def _intelligent_diagnostics(self):
        """Run intelligent diagnostics with symptom analysis."""
        # Common symptoms to diagnose
        symptom_choices = [
            ("connection", "Connection refused to meshtasticd"),
            ("no_nodes", "No nodes visible in mesh"),
            ("weak_signal", "Weak signal / low SNR"),
            ("timeout", "Message timeouts"),
            ("service", "Service not starting"),
            ("custom", "Describe custom symptom"),
            ("back", "Back"),
        ]

        while True:
            choice = self.ctx.dialog.menu(
                "Intelligent Diagnostics",
                "Select a symptom to diagnose:",
                symptom_choices
            )

            if choice is None or choice == "back":
                break

            symptom_text = None
            if choice == "custom":
                symptom_text = self.ctx.dialog.inputbox(
                    "Custom Symptom",
                    "Describe the issue you're experiencing:"
                )
                if not symptom_text:
                    continue
            else:
                # Map choice to symptom text
                symptom_map = {
                    "connection": "Connection refused to meshtasticd on port 4403",
                    "no_nodes": "No nodes visible in mesh network",
                    "weak_signal": "Weak signal with low SNR values",
                    "timeout": "Message timeouts when sending",
                    "service": "Service meshtasticd failed to start",
                }
                symptom_text = symptom_map.get(choice, choice)

            self._run_diagnosis(symptom_text)

    def _run_diagnosis(self, symptom: str):
        """Run diagnosis on a symptom."""
        self.ctx.dialog.infobox("Analyzing", f"Analyzing: {symptom[:40]}...")

        if not _HAS_DIAGNOSTICS:
            self.ctx.dialog.msgbox(
                "Error",
                "Diagnostic engine not available.\n\n"
                "Ensure you're running from the src/ directory."
            )
            return

        try:
            # Run diagnosis
            diagnosis_result = diagnose(
                symptom,
                category=Category.CONNECTIVITY,
                severity=Severity.ERROR
            )

            if diagnosis_result:
                # Format diagnosis for display
                result_lines = [
                    f"SYMPTOM: {symptom}",
                    "",
                    f"LIKELY CAUSE:",
                    f"  {diagnosis_result.likely_cause}",
                    "",
                    f"CONFIDENCE: {diagnosis_result.confidence:.0%}",
                    "",
                ]

                if diagnosis_result.evidence:
                    result_lines.append("EVIDENCE:")
                    for ev in diagnosis_result.evidence[:3]:
                        result_lines.append(f"  - {ev}")
                    result_lines.append("")

                if diagnosis_result.suggestions:
                    result_lines.append("SUGGESTIONS:")
                    for i, sug in enumerate(diagnosis_result.suggestions[:5], 1):
                        result_lines.append(f"  {i}. {sug}")
                    result_lines.append("")

                if diagnosis_result.auto_recoverable:
                    result_lines.append(f"AUTO-RECOVERY: {diagnosis_result.recovery_action}")

                self.ctx.dialog.msgbox(
                    "Diagnosis Result",
                    "\n".join(result_lines)
                )
            else:
                self.ctx.dialog.msgbox(
                    "Diagnosis",
                    f"No specific diagnosis found for:\n{symptom}\n\n"
                    "Try the Knowledge Base for general information,\n"
                    "or use Claude Assistant for detailed help."
                )
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Diagnosis failed: {e}")

    # =========================================================================
    # Knowledge Base
    # =========================================================================

    def _knowledge_base_query(self):
        """Query the knowledge base for mesh networking concepts."""
        # Common topics
        topic_choices = [
            ("snr", "What is SNR?"),
            ("rssi", "What is RSSI?"),
            ("lora", "How does LoRa work?"),
            ("meshtastic", "Meshtastic basics"),
            ("reticulum", "Reticulum basics"),
            ("antenna", "Antenna selection"),
            ("range", "Improving range"),
            ("custom", "Custom query"),
            ("back", "Back"),
        ]

        while True:
            choice = self.ctx.dialog.menu(
                "Knowledge Base",
                "Select a topic or enter custom query:",
                topic_choices
            )

            if choice is None or choice == "back":
                break

            query = None
            if choice == "custom":
                query = self.ctx.dialog.inputbox(
                    "Knowledge Query",
                    "Enter your question about mesh networking:"
                )
                if not query:
                    continue
            else:
                query_map = {
                    "snr": "What is SNR?",
                    "rssi": "What is RSSI?",
                    "lora": "How does LoRa modulation work?",
                    "meshtastic": "What is Meshtastic and how does it work?",
                    "reticulum": "What is Reticulum Network Stack?",
                    "antenna": "How do I choose the right antenna?",
                    "range": "How can I improve my mesh range?",
                }
                query = query_map.get(choice, choice)

            self._query_knowledge(query)

    def _query_knowledge(self, query: str):
        """Query the knowledge base."""
        self.ctx.dialog.infobox("Searching", f"Searching: {query[:40]}...")

        if not _HAS_KNOWLEDGE:
            self.ctx.dialog.msgbox(
                "Error",
                "Knowledge base not available.\n\n"
                "Ensure you're running from the src/ directory."
            )
            return

        try:
            kb = get_knowledge_base()
            results = kb.query(query)

            if results:
                # Format results for display
                result_lines = [f"QUERY: {query}", ""]

                for i, (result, _score) in enumerate(results[:3], 1):
                    result_lines.append(f"--- Result {i}: {result.title} ---")
                    # Truncate content for dialog display
                    content = result.content.strip()
                    if len(content) > 800:
                        content = content[:800] + "..."
                    result_lines.append(content)
                    result_lines.append("")

                self.ctx.dialog.msgbox(
                    "Knowledge Base Results",
                    "\n".join(result_lines)
                )
            else:
                self.ctx.dialog.msgbox(
                    "No Results",
                    f"No knowledge base entries found for:\n{query}\n\n"
                    "Try different keywords or use Claude Assistant."
                )
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Query failed: {e}")

    # =========================================================================
    # Claude Assistant
    # =========================================================================

    def _claude_assistant(self):
        """Claude Assistant — first says which AI assist this box ACTUALLY has.

        The old banner said "Mode: PRO — Full Claude AI capabilities" whenever
        ANTHROPIC_API_KEY was set, even with no `anthropic` package (it could
        never answer), and a reply whose first block was a thinking block
        fell back to the knowledge base without a word. Now: measured
        availability, the fallback reason on every answer, and the
        subscription path (Claude Code in the repo) named — an API SDK cannot
        use a Claude subscription (item 5, 2026-09-30).
        """
        if not _HAS_ASSISTANT:
            self.ctx.dialog.msgbox(
                "Error",
                "Claude assistant not available.\n\n"
                "Ensure you're running from the src/ directory."
            )
            return
        from pathlib import Path as _Path
        from utils.claude_assistant import check_availability
        av = check_availability()
        repo = _Path(__file__).resolve().parents[3]
        lines = ["AI assist on this box (checked now):", ""]
        if av.api == "configured":
            lines.append(f"  Claude API: {av.detail}")
        else:
            lines.append("  Claude API: not in use —")
            lines.append(f"    {av.detail}")
        if av.claude_code:
            lines.append("  Claude Code (Claude subscription): installed —")
            lines.append(f"    as your user: cd {repo} && claude")
            lines.append("    (MeshAnchor's skills, rules and checks load there)")
        else:
            lines.append("  Claude Code (Claude subscription): not found")
            lines.append("    (checked PATH and ~/.local/bin)")
        lines += ["", "Each answer says whether the Claude API or the local",
                  "knowledge base answered it — and why, if not the API."]
        self.ctx.dialog.msgbox("Claude Assistant", "\n".join(lines))

        # The title follows the LAST ACTUAL answerer, never the banner's hope.
        label = "Claude API configured" if av.api == "configured" else "local knowledge base"
        assistant = ClaudeAssistant()      # one per session: history carries over
        while True:
            question = self.ctx.dialog.inputbox(
                f"Claude Assistant ({label})",
                "Ask a question about mesh networking:\n(Enter blank to exit)"
            )
            if not question:
                break
            mode = self._ask_assistant(question, assistant)
            if mode == "pro":
                label = "Claude API"
            elif mode == "standalone":
                label = "local knowledge base"

    def _ask_assistant(self, question: str, assistant=None):
        """Ask the Claude assistant; the answer says who answered, and why not the API."""
        self.ctx.dialog.infobox("Thinking", f"Processing: {question[:40]}...")

        if not _HAS_ASSISTANT:
            self.ctx.dialog.msgbox(
                "Error",
                "Claude assistant not available.\n\n"
                "Ensure you're running from the src/ directory."
            )
            return

        try:
            assistant = assistant or ClaudeAssistant()
            response = assistant.ask(question)

            result_lines = [
                f"Q: {question}",
                "",
                "ANSWER:",
                response.answer,
                "",
            ]

            if response.suggested_actions:
                result_lines.append("SUGGESTED ACTIONS:")
                for action in response.suggested_actions[:3]:
                    result_lines.append(f"  - {action}")
                result_lines.append("")

            if response.mode.value == "pro":
                from utils.claude_assistant import DEFAULT_ASSISTANT_MODEL
                result_lines.append(f"Answered by: Claude API ({DEFAULT_ASSISTANT_MODEL})")
            else:
                result_lines.append("Answered by: local knowledge base")
                if getattr(response, "fallback_reason", ""):
                    result_lines.append(f"Claude API NOT used: {response.fallback_reason}")
            if response.confidence > 0:
                result_lines.append(f"Confidence: {response.confidence:.0%}")

            self.ctx.dialog.msgbox(
                "Claude Assistant",
                "\n".join(result_lines)
            )
            return response.mode.value
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Assistant failed: {e}")
            return None

    # =========================================================================
    # Coverage Map
    # =========================================================================

    @staticmethod
    def _unread_text(lines) -> str:
        """For the dialog: what was not read, so nodes may be missing."""
        if not lines:
            return ""
        return "\n\nNot everything was read, nodes may be missing:\n" + "\n".join(f"  {line}" for line in lines)

    def _generate_coverage_map(self):
        """Generate a coverage map and open in browser."""
        # Get node data source
        source_choices = [
            ("all", "All sources (recommended)"),
            ("live", "Live from meshtasticd only"),
            ("mqtt", "From MQTT broker"),
            ("file", "From saved node file"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu(
            "Coverage Map",
            "Select node data source:",
            source_choices
        )

        if choice is None or choice == "back":
            return

        self.ctx.dialog.infobox("Generating", "Creating coverage map...")

        try:
            from utils.coverage_map import CoverageMapGenerator
            from utils.paths import get_real_user_home

            generator = CoverageMapGenerator()

            if choice == "all":
                # Use MapDataCollector to get nodes from ALL sources
                # (meshtasticd, MQTT, node_cache.json, RNS cache)
                MapDataCollector = _load_map_data_collector()
                if MapDataCollector is None:
                    self.ctx.dialog.msgbox("Error", "MapDataCollector not available.")
                    return
                collector = MapDataCollector()
                geojson = collector.collect()
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from all sources..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from any source.\n\n"
                        "Check meshtasticd, MQTT, or node cache."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "live":
                # Get nodes from meshtasticd only
                geojson = self._get_nodes_geojson_by_source("meshtasticd")
                if geojson.get("error"):
                    self.ctx.dialog.msgbox("Error", f"No node data: {geojson['error']}.")
                    return
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from meshtasticd..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from meshtasticd.\n\n"
                        "Ensure meshtasticd is running and has nodes with GPS."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "mqtt":
                # Get nodes from MQTT cache only
                geojson = self._get_nodes_geojson_by_source("mqtt")
                if geojson.get("error"):
                    self.ctx.dialog.msgbox("Error", f"No node data: {geojson['error']}.")
                    return
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from MQTT..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from MQTT cache.\n\n"
                        "MQTT nodes are cached when monitoring is running."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "file":
                # Load from file
                file_path = self.ctx.dialog.inputbox(
                    "Node File",
                    "Enter path to node JSON file:"
                )
                if not file_path:
                    return
                try:
                    with open(file_path) as f:
                        data = json.load(f)
                    generator.add_nodes_from_geojson(data)
                except Exception as e:
                    self.ctx.dialog.msgbox("Error", f"Failed to load file: {e}")
                    return

            # Generate map
            output_dir = get_real_user_home() / ".local" / "share" / "meshanchor"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / "coverage_map.html"

            generator.generate(str(output_file))

            # Open in browser
            self.ctx.dialog.msgbox(
                "Map Generated",
                f"Coverage map saved to:\n{output_file}{self._unread_text(generator.unread)}\n\n"
                "Opening in browser..."
            )

            # Open browser in background
            self._open_in_browser(str(output_file))

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Map generation failed: {e}")

    def _get_nodes_geojson_by_source(self, source: str) -> dict:
        """Get nodes from a specific source using MapDataCollector.

        Args:
            source: Source filter - "meshtasticd", "mqtt", or "rns"

        Returns:
            GeoJSON FeatureCollection filtered to the specified source.
        """
        MapDataCollector = _load_map_data_collector()
        if MapDataCollector is None:
            return {"type": "FeatureCollection", "features": [], "error": "the map stack is not installed"}

        try:
            origin, network, reporters = _COVERAGE_SOURCES[source]
            collector = MapDataCollector()
            geojson = collector.collect()

            # Filter features by source
            filtered_features = [
                f for f in geojson.get('features', [])
                if f.get('properties', {}).get('source_origin') == origin
                and network in (None, f['properties'].get('network'))
            ]
            gaps = (geojson.get("properties") or {}).get("source_gaps") or []

            return {
                "type": "FeatureCollection",
                "features": filtered_features,
                "properties": {
                    "source": source,
                    "count": len(filtered_features),
                    "source_gaps": [g for g in gaps if isinstance(g, dict) and g.get("source") in reporters],
                }
            }
        except Exception as e:
            logger.debug("GeoJSON collection failed: %s", e)
            return {"type": "FeatureCollection", "features": [], "error": str(e) or type(e).__name__}

    def _open_in_browser(self, url: str):
        """Open URL in browser (in background thread).

        Handles running as root by using sudo -u to run browser as real user.
        On headless/SSH sessions, shows the URL for manual access instead.
        """
        # On headless/SSH, show URL instead of trying to open browser
        if self._is_headless():
            self.ctx.dialog.msgbox(
                "No Display",
                f"No graphical display detected (headless/SSH).\n\n"
                f"Open this URL in your local browser:\n{url}"
            )
            return

        def do_open():
            try:
                # When running as root, use sudo -u to run as real user
                real_user = os.environ.get('SUDO_USER')
                if os.geteuid() == 0 and real_user:
                    subprocess.run(
                        ['sudo', '-u', real_user, 'xdg-open', url],
                        capture_output=True,
                        timeout=10
                    )
                else:
                    # Not root or no SUDO_USER - try xdg-open directly
                    subprocess.run(
                        ['xdg-open', url],
                        capture_output=True,
                        timeout=10
                    )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                try:
                    webbrowser.open(url)
                except (webbrowser.Error, OSError):
                    pass

        threading.Thread(target=do_open, daemon=True).start()

    # =========================================================================
    # Heatmap Generation
    # =========================================================================

    def _generate_heatmap(self):
        """Generate a node density heatmap and open in browser."""
        self.ctx.dialog.infobox("Generating", "Creating node density heatmap...")

        MapDataCollector = _load_map_data_collector()
        if MapDataCollector is None:
            self.ctx.dialog.msgbox("Error", "MapDataCollector not available.")
            return

        try:
            from utils.coverage_map import CoverageMapGenerator
            from utils.paths import get_real_user_home

            generator = CoverageMapGenerator()

            # Collect nodes from all sources
            collector = MapDataCollector()
            geojson = collector.collect()
            features = geojson.get('features', [])
            if features:
                generator.add_nodes_from_geojson(geojson)
            else:
                self.ctx.dialog.msgbox(
                    "No Nodes",
                    "No nodes found from any source.\n\n"
                    "Check meshtasticd, MQTT, or node cache."
                    + self._unread_text(unread_sources(geojson.get("properties")))
                )
                return

            # Generate heatmap
            output_dir = get_real_user_home() / ".local" / "share" / "meshanchor"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = str(output_dir / "coverage_heatmap.html")

            result_path = generator.generate_heatmap(output_path=output_file)

            self.ctx.dialog.msgbox(
                "Heatmap Generated",
                f"Node density heatmap saved to:\n{result_path}{self._unread_text(generator.unread)}\n\n"
                "Opening in browser..."
            )
            self._open_in_browser(result_path)

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Heatmap generation failed: {e}")

    # =========================================================================
    # Tile Cache Manager
    # =========================================================================

    def _tile_cache_menu(self):
        """Manage offline tile cache for maps."""
        while True:
            choices = [
                ("stats", "Cache Stats         View tile cache status"),
                ("download", "Download Region     Cache tiles for area"),
                ("estimate", "Estimate Size       Preview download size"),
                ("clear", "Clear Expired       Remove old tiles"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Offline Tile Cache",
                "Manage cached map tiles for offline use:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "stats": ("Cache Stats", self._tile_cache_stats),
                "download": ("Download Region", self._tile_cache_download),
                "estimate": ("Estimate Size", self._tile_cache_estimate),
                "clear": ("Clear Expired", self._tile_cache_clear),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "AIToolsHandler._tile_cache_menu")

    def _tile_cache_stats(self):
        """Display tile cache statistics."""
        if not _HAS_TILE_CACHE:
            self.ctx.dialog.msgbox("Error", "Tile cache module not available.")
            return

        try:
            cache = TileCache()
            stats = cache.get_stats()

            info = [
                f"Cached Tiles: {stats['tile_count']}",
                f"Cache Size:   {stats['size_mb']:.1f} MB",
            ]
            if stats.get('oldest'):
                info.append(f"Oldest Tile:  {stats['oldest']}")
            if stats.get('newest'):
                info.append(f"Newest Tile:  {stats['newest']}")
            if stats['tile_count'] == 0:
                info.append("")
                info.append("No tiles cached yet. Use 'Download Region'")
                info.append("to cache tiles for offline map viewing.")

            self.ctx.dialog.msgbox("Tile Cache Stats", "\n".join(info))
        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Failed to get cache stats: {e}")

    def _tile_cache_download(self):
        """Download tiles for a geographic region."""
        if not _HAS_TILE_CACHE:
            self.ctx.dialog.msgbox("Error", "Tile cache module not available.")
            return

        try:
            # Get bounds from user
            region_choices = [
                ("hawaii", "Hawaii              (18.5-22.5N, 160.5-154.5W)"),
                ("custom", "Custom Region       Enter coordinates"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Download Region",
                "Select region to cache tiles for:",
                region_choices
            )

            if choice is None or choice == "back":
                return

            if choice == "hawaii":
                bounds = HAWAII_BOUNDS
            elif choice == "custom":
                coords = self.ctx.dialog.inputbox(
                    "Custom Region",
                    "Enter bounds as: south,west,north,east\n"
                    "Example: 21.0,-158.5,21.7,-157.5"
                )
                if not coords:
                    return
                try:
                    parts = [float(x.strip()) for x in coords.split(',')]
                    if len(parts) != 4:
                        self.ctx.dialog.msgbox("Error", "Enter exactly 4 coordinates.")
                        return
                    bounds = tuple(parts)
                except ValueError:
                    self.ctx.dialog.msgbox("Error", "Invalid coordinates.")
                    return
            else:
                return

            # Estimate first
            estimate = TileCache.estimate_download_size(bounds)
            if 'error' in estimate:
                self.ctx.dialog.msgbox("Error", estimate['error'])
                return

            confirm = self.ctx.dialog.yesno(
                "Confirm Download",
                f"Tiles to download: {estimate['total_tiles']}\n"
                f"Estimated size: {estimate['estimated_mb']:.1f} MB\n\n"
                "Proceed with download?"
            )

            if not confirm:
                return

            self.ctx.dialog.infobox("Downloading", "Caching tiles... This may take a while.")

            cache = TileCache()
            result = cache.download_region(bounds)

            if 'error' in result:
                self.ctx.dialog.msgbox("Error", result['error'])
            else:
                self.ctx.dialog.msgbox(
                    "Download Complete",
                    f"Downloaded: {result['downloaded']} tiles\n"
                    f"Skipped (cached): {result['skipped']}\n"
                    f"Failed: {result['failed']}"
                )

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Tile download failed: {e}")

    def _tile_cache_estimate(self):
        """Estimate download size for a region."""
        if not _HAS_TILE_CACHE:
            self.ctx.dialog.msgbox("Error", "Tile cache module not available.")
            return

        try:
            coords = self.ctx.dialog.inputbox(
                "Estimate Size",
                "Enter bounds as: south,west,north,east\n"
                "Example: 21.0,-158.5,21.7,-157.5\n"
                "(Leave empty for Hawaii)"
            )

            if coords:
                try:
                    parts = [float(x.strip()) for x in coords.split(',')]
                    if len(parts) != 4:
                        self.ctx.dialog.msgbox("Error", "Enter exactly 4 coordinates.")
                        return
                    bounds = tuple(parts)
                except ValueError:
                    self.ctx.dialog.msgbox("Error", "Invalid coordinates.")
                    return
            else:
                bounds = HAWAII_BOUNDS

            estimate = TileCache.estimate_download_size(bounds)

            if 'error' in estimate:
                self.ctx.dialog.msgbox("Error", estimate['error'])
            else:
                self.ctx.dialog.msgbox(
                    "Download Estimate",
                    f"Region: ({bounds[0]:.1f}, {bounds[1]:.1f}) to "
                    f"({bounds[2]:.1f}, {bounds[3]:.1f})\n"
                    f"Tile count: {estimate['total_tiles']}\n"
                    f"Estimated size: {estimate['estimated_mb']:.1f} MB\n"
                    f"Within limit: {'Yes' if estimate['within_limit'] else 'No'}"
                )

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Estimation failed: {e}")

    def _tile_cache_clear(self):
        """Clear expired tiles from cache."""
        if not _HAS_TILE_CACHE:
            self.ctx.dialog.msgbox("Error", "Tile cache module not available.")
            return

        try:
            confirm = self.ctx.dialog.yesno(
                "Clear Expired Tiles",
                "Remove tiles older than 30 days?\n\n"
                "This frees disk space but requires re-download\n"
                "for offline use."
            )

            if not confirm:
                return

            cache = TileCache()
            result = cache.clear_expired()

            freed_mb = result['bytes_freed'] / (1024 * 1024)
            self.ctx.dialog.msgbox(
                "Cache Cleared",
                f"Removed: {result['removed']} expired tiles\n"
                f"Space freed: {freed_mb:.1f} MB"
            )

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Cache clear failed: {e}")
