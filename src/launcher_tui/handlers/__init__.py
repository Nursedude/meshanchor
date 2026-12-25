"""
TUI Command Handlers — Registry-based dispatch replacements for mixins.

Each module in this package contains one handler class that implements
the CommandHandler protocol from handler_protocol.py.

Usage:
    from handlers import get_all_handlers
    for handler_cls in get_all_handlers():
        registry.register(handler_cls())
"""

from typing import List, Type


def get_all_handlers() -> List[Type]:
    """Return all handler classes for registration.

    New handlers are added here as mixins are converted.
    Import is deferred to avoid circular dependencies.
    """
    handlers: List[Type] = []

    # Phase 1 pilot handlers
    from handlers.latency import LatencyHandler
    from handlers.amateur_radio import AmateurRadioHandler
    from handlers.analytics import AnalyticsHandler
    from handlers.delivery import DeliveryHandler
    from handlers.rf_tools import RFToolsHandler
    handlers.extend([
        LatencyHandler,
        AmateurRadioHandler,
        AnalyticsHandler,
        DeliveryHandler,
        RFToolsHandler,
    ])

    # Batch 1 handlers
    from handlers.node_health import NodeHealthHandler
    from handlers.metrics import MetricsHandler
    from handlers.propagation import PropagationHandler
    from handlers.site_planner import SitePlannerHandler
    from handlers.sdr import SDRHandler
    from handlers.link_quality import LinkQualityHandler
    from handlers.webhooks import WebhooksHandler
    from handlers.network_tools import NetworkToolsHandler
    # NanoVNA antenna analyzer — ported from MeshForge 2026-09-15. Its
    # driver sat unreachable in the unloaded plugins/ tree here too.
    from handlers.nanovna import NanoVNAHandler
    handlers.extend([
        NodeHealthHandler,
        MetricsHandler,
        PropagationHandler,
        SitePlannerHandler,
        SDRHandler,
        LinkQualityHandler,
        WebhooksHandler,
        NetworkToolsHandler,
        NanoVNAHandler,
    ])

    # Batch 2 handlers
    from handlers.favorites import FavoritesHandler
    from handlers.messaging import MessagingHandler
    from handlers.aredn import AREDNHandler
    from handlers.rnode import RNodeHandler
    from handlers.device_backup import BackupHandler
    from handlers.logs import LogsHandler
    from handlers.hardware import HardwareHandler
    from handlers.service_discovery import ServiceDiscoveryHandler
    handlers.extend([
        FavoritesHandler,
        MessagingHandler,
        AREDNHandler,
        RNodeHandler,
        BackupHandler,
        LogsHandler,
        HardwareHandler,
        ServiceDiscoveryHandler,
    ])

    # Batch 3 — MeshCore (primary), gateway, settings
    from handlers.gateway import GatewayHandler
    from handlers.radio_menu import RadioMenuHandler
    from handlers.settings import SettingsHandler
    from handlers.meshcore import MeshCoreHandler
    from handlers.updates import UpdatesHandler
    handlers.extend([
        MeshCoreHandler,  # Primary radio — listed first
        GatewayHandler,
        RadioMenuHandler,
        SettingsHandler,
        UpdatesHandler,
    ])

    # Batch 4 — dashboard, quick actions, emergency mode
    from handlers.dashboard import DashboardHandler
    from handlers.quick_actions import QuickActionsHandler
    from handlers.emergency_mode import EmergencyModeHandler
    handlers.extend([
        DashboardHandler,
        QuickActionsHandler,
        EmergencyModeHandler,
    ])

    # Batch 5 — topology, traffic inspector, tactical ops
    from handlers.topology import TopologyHandler
    from handlers.traffic_inspector import TrafficInspectorHandler
    from handlers.tactical_ops import TacticalOpsHandler
    handlers.extend([
        TopologyHandler,
        TrafficInspectorHandler,
        TacticalOpsHandler,
    ])

    # Batch 6 — RNS handlers (6 sub-handlers + thin dispatcher)
    from handlers.rns_config import RNSConfigHandler
    from handlers.rns_diagnostics import RNSDiagnosticsHandler
    from handlers.rns_interfaces import RNSInterfacesHandler
    from handlers.rns_monitor import RNSMonitorHandler
    from handlers.rns_sniffer import RNSSnifferHandler
    from handlers.rns_tools import RNSToolsHandler
    from handlers.rns_menu import RNSMenuHandler
    handlers.extend([
        RNSConfigHandler,
        RNSDiagnosticsHandler,
        RNSInterfacesHandler,
        RNSMonitorHandler,
        RNSSnifferHandler,
        RNSToolsHandler,
        RNSMenuHandler,
    ])

    # Batch 7 — service menu, MQTT, broker, web client
    from handlers.service_menu import ServiceMenuHandler
    from handlers.mqtt import MQTTHandler
    from handlers.broker import BrokerHandler
    from handlers.web_client import WebClientHandler
    handlers.extend([
        ServiceMenuHandler,
        MQTTHandler,
        BrokerHandler,
        WebClientHandler,
    ])

    # Batch 8 — AI tools, system tools, NomadNet, first run
    from handlers.ai_tools import AIToolsHandler
    from handlers.auto_review import AutoReviewHandler
    from handlers.db_audit import DBAuditHandler
    from handlers.security_check import SecurityCheckHandler
    from handlers.radio_account import RadioAccountHandler
    from handlers.system_tools import SystemToolsHandler
    from handlers.nomadnet import NomadNetHandler
    from handlers.first_run import FirstRunHandler
    handlers.extend([
        AIToolsHandler,
        AutoReviewHandler,
        DBAuditHandler,
        SecurityCheckHandler,
        RadioAccountHandler,
        SystemToolsHandler,
        NomadNetHandler,
        FirstRunHandler,
    ])

    # Batch 9 — removed: meshtasticd handlers (Meshtastic-specific)
    # MeshAnchor uses MeshCore as primary radio; Meshtastic is optional gateway only

    # Batch 10 — QA cleanup: about, daemon, reboot, diagnostics, config API
    from handlers.about import AboutHandler
    from handlers.daemon import DaemonHandler
    from handlers.reboot import RebootHandler
    from handlers.diagnostics import DiagnosticsHandler
    from handlers.config_api import ConfigAPIHandler
    handlers.extend([
        AboutHandler,
        DaemonHandler,
        RebootHandler,
        DiagnosticsHandler,
        ConfigAPIHandler,
    ])

    # Batch 11 — automation (auto-ping, auto-traceroute, auto-welcome)
    from handlers.automation import AutomationHandler
    handlers.append(AutomationHandler)

    # Batch 12 — TX load balancer (dual-radio)
    from handlers.load_balancer import LoadBalancerHandler
    handlers.append(LoadBalancerHandler)

    # Batch 13 — dual-radio failover setup
    from handlers.dual_radio_failover import DualRadioFailoverHandler
    handlers.append(DualRadioFailoverHandler)

    # Batch 14 — startup health (extracted from main.py for dispatcher principle)
    from handlers.startup_health import StartupHealthHandler
    handlers.append(StartupHealthHandler)

    # Batch 15 — mesh alerts + demo mode (meshing_around integration)
    from handlers.mesh_alerts import MeshAlertsHandler
    from handlers.demo import DemoHandler
    handlers.extend([
        MeshAlertsHandler,
        DemoHandler,
    ])

    # Batch 16 — Phase 6: meshforge-maps :8808 plugin scaffold
    from handlers.meshforge_maps import MeshforgeMapsHandler
    handlers.append(MeshforgeMapsHandler)

    # Batch 17 — Phase 8.2: persistent MeshCore chat pane (tmux-wrapped)
    # + MeshChatX LXMF web client (ported from MeshForge).
    from handlers.chat_pane import ChatPaneHandler
    from handlers.meshchatx import MeshChatXHandler
    handlers.extend([
        ChatPaneHandler,
        MeshChatXHandler,
    ])

    # Batch 18 — MN-2: Gateway field-test handlers ported from MeshForge.
    # Both gated feature_flag="gateway"; under MESHCORE profile they collapse.
    from handlers.gateway_preflight import GatewayPreflightHandler
    from handlers.test_gateway_rx import TestGatewayRxHandler
    handlers.extend([
        GatewayPreflightHandler,
        TestGatewayRxHandler,
    ])

    # Batch 19 — MN-1a: Meshtastic channel configuration editor.
    # The other five meshtasticd_* handlers in MN-1's original scope
    # remained deferred to MN-1b — they require ~2,600 LOC of core/*
    # infrastructure that MeshAnchor does not ship.
    from handlers.channel_config import ChannelConfigHandler
    handlers.append(ChannelConfigHandler)

    # Batch 20 — MeshCore operator-placement: pin nodes on the map.
    # MeshCore advertisements don't carry GPS, so this handler is the
    # operator-facing way to make discovered (or known-but-unheard)
    # MeshCore nodes show up as map markers.
    from handlers.meshcore_positions import MeshCorePositionsHandler
    handlers.append(MeshCorePositionsHandler)

    # Batch 21 — MeshCore CLI passthrough: drop the operator into
    # meshcore-cli with the daemon's radio ownership handed off cleanly.
    from handlers.meshcore_cli import MeshCoreCLIHandler
    handlers.append(MeshCoreCLIHandler)

    # Batch 22 — Fleet Monitor (Session 2): NOC SLO + activity + peer
    # rollup + federation peers. Surfaces the same /fleet/* JSON the
    # always-on web dashboard renders, so the TUI is the source of truth.
    from handlers.fleet_monitor import FleetMonitorHandler
    handlers.append(FleetMonitorHandler)

    # Batch 23 — Stack Health (T0 of cmd/diag/analyzer triad).
    # Sister to MeshForge's FleetHealthHandler (commit 6812fd2 there).
    # Local silence-mode detection — complements FleetMonitor's
    # multi-host rollup view with "is MY stack stuck?".
    from handlers.fleet_health import FleetHealthHandler
    handlers.append(FleetHealthHandler)

    # NOC Read Grants (twin of MeshForge's; 2nd acting carve-out — box_truth_grant.py, typed confirm)
    from handlers.noc_grants import NocGrantsHandler
    handlers.append(NocGrantsHandler)

    # Batch 24 — LXMF Broadcast Bridge diagnostic + Subscribe Local
    # Client. Closes the gap where local NomadNet never landed in the
    # bridge's SQLite subscriber DB (so MeshCore broadcasts reached
    # remote subscribers but the on-box client stayed silent).
    from handlers.lxmf_broadcast import LXMFBroadcastHandler
    handlers.append(LXMFBroadcastHandler)

    return handlers
