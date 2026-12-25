"""
Broker Handler — MQTT broker profile management for the TUI.

Converted from broker_mixin.py as part of the mixin-to-registry migration.
Provides broker profiles (private/public/custom), mosquitto service management,
radio MQTT setup, and connection testing.

Uses load_mqtt_config/save_mqtt_config from handlers.mqtt for cross-handler
config access.
"""

import logging
import os
import subprocess
from dataclasses import replace as replace_profile
from typing import Optional

from backend import blank_secret
from handler_protocol import BaseHandler
from utils.safe_import import safe_import
from utils.secret_scrub import scrub_secret

logger = logging.getLogger(__name__)

# Import broker profiles
(BrokerProfile, BrokerType, create_private_profile, create_public_profile,
 create_custom_profile, load_profiles, save_profiles, set_active_profile,
 get_active_profile, ensure_default_profiles, generate_mosquitto_conf,
 generate_mosquitto_acl, install_mosquitto_config, check_mosquitto_installed,
 check_mosquitto_running, restart_mosquitto, enable_mosquitto_at_boot,
 get_meshtastic_mqtt_setup_commands,
 _HAS_BROKER_PROFILES) = safe_import(
    'utils.broker_profiles',
    'BrokerProfile', 'BrokerType', 'create_private_profile', 'create_public_profile',
    'create_custom_profile', 'load_profiles', 'save_profiles', 'set_active_profile',
    'get_active_profile', 'ensure_default_profiles', 'generate_mosquitto_conf',
    'generate_mosquitto_acl', 'install_mosquitto_config', 'check_mosquitto_installed',
    'check_mosquitto_running', 'restart_mosquitto', 'enable_mosquitto_at_boot',
    'get_meshtastic_mqtt_setup_commands',
)


class BrokerHandler(BaseHandler):
    """TUI handler for MQTT broker profile management."""

    handler_id = "broker"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("broker-menu", "Broker Manager      MQTT broker setup", "mqtt"),
        ]

    def execute(self, action):
        if action == "broker-menu":
            self._broker_menu()

    def _broker_menu(self):
        """MQTT Broker management menu."""
        if not _HAS_BROKER_PROFILES:
            self.ctx.dialog.msgbox(
                "Module Unavailable",
                "Broker profiles module not found.\n\n"
                "Ensure utils/broker_profiles.py exists."
            )
            return

        self._offer_store_repair()       # once per menu entry, never a loop nag
        while True:
            profiles = ensure_default_profiles()
            active = get_active_profile(profiles)
            active_name = active.display_name if active else "None"

            installed, _ = check_mosquitto_installed()
            running, _ = check_mosquitto_running()

            mosquitto_status = "Not installed"
            if installed and running:
                mosquitto_status = "Running"
            elif installed:
                mosquitto_status = "Installed (stopped)"

            choices = [
                ("profiles", f"Broker Profiles     Active: {active_name[:20]}"),
                ("private", "Setup Private Broker  MeshAnchor mosquitto"),
                ("public", "Use Public Broker     mqtt.meshtastic.org"),
                ("custom", "Add Custom Broker     Your own server"),
                ("mosquitto", f"Mosquitto Service    {mosquitto_status}"),
                ("radio", "Radio MQTT Setup      Configure device uplink"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "MQTT Broker Manager",
                "Manage MQTT broker for Meshtastic <-> RNS bridging.\n\n"
                "A private broker enables MeshAnchor as the central\n"
                "message hub between mesh networks.",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "profiles": ("Broker Profiles", self._broker_profiles_menu),
                "private": ("Private Broker Setup", self._setup_private_broker),
                "public": ("Public Broker Setup", self._setup_public_broker),
                "custom": ("Custom Broker Setup", self._setup_custom_broker),
                "mosquitto": ("Mosquitto Service", self._mosquitto_service_menu),
                "radio": ("Radio MQTT Setup", self._radio_mqtt_setup),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "BrokerHandler._broker_menu")

    def _broker_profiles_menu(self):
        """View and manage broker profiles."""
        self._offer_store_repair()
        profiles = ensure_default_profiles()

        while True:
            choices = []
            for name, profile in profiles.items():
                active_marker = " [ACTIVE]" if profile.is_active else ""
                ptype = profile.broker_type.upper()[:4]
                choices.append(
                    (name, f"[{ptype}] {profile.host}:{profile.port}{active_marker}")
                )
            choices.append(("back", "Back"))

            choice = self.ctx.dialog.menu(
                f"Broker Profiles ({len(profiles)})",
                "Select a profile to view/activate:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice in profiles:
                self._profile_detail_menu(choice, profiles)
                profiles = load_profiles()

    def _profile_detail_menu(self, name: str, profiles: dict):
        """Show profile details and management options."""
        profile = profiles[name]

        while True:
            lines = [
                f"Profile: {name}",
                f"Type: {profile.broker_type}",
                f"Host: {profile.host}:{profile.port}",
                f"Username: {profile.username or '(anonymous)'}",
                f"TLS: {'Yes' if profile.use_tls else 'No'}",
                f"Channel: {profile.channel}",
                f"Region: {profile.region}",
                f"Topic: {profile.topic_filter}",
                f"Active: {'Yes' if profile.is_active else 'No'}",
            ]
            if profile.broker_type == BrokerType.PRIVATE.value:
                lines.append(self._listener_line(profile))
                from utils.broker_exposure import exposure_warning
                lines.append(self._installed_line(profile))
                lines += exposure_warning(profile.port)
            lines += ["", profile.description]

            choices = [
                ("activate", "Set as Active Profile"),
                ("apply", "Apply to MQTT Subscriber"),
                ("radio", "Show Radio Setup Commands"),
            ]

            if profile.broker_type == BrokerType.PRIVATE.value:
                choices.append(("install", "Install Mosquitto Config"))
                choices.append(("conf", "View mosquitto.conf"))
                choices.append(("lan", "LAN listener: turn "
                                + ("OFF" if profile.lan_listener else "ON")))

            choices.extend([
                ("delete", "Delete Profile"),
                ("back", "Back"),
            ])

            choice = self.ctx.dialog.menu(
                f"Profile: {name}",
                "\n".join(lines),
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "activate":
                if set_active_profile(name, profiles):
                    profile.is_active = True
                    self.ctx.dialog.msgbox("Activated", f"Profile '{name}' is now active.")
                else:
                    self.ctx.dialog.msgbox("Save Failed", self._save_failed_text())

            elif choice == "apply":
                self._apply_profile_to_mqtt(profile)

            elif choice == "radio":
                cmds = get_meshtastic_mqtt_setup_commands(profile)
                # SEC-3/B r1 #4: these commands point a radio on ANOTHER node
                # at this broker — say what the installed broker lets it reach
                reach = ("\n".join(self._reach_lines(profile)) + "\n\n"
                         if profile.broker_type == BrokerType.PRIVATE.value else "")
                self.ctx.dialog.msgbox(
                    "Radio MQTT Setup",
                    f"{reach}Run these commands to configure your radio:\n\n{cmds}",
                    width=70
                )

            elif choice == "install":
                self._install_broker_config(profile)

            elif choice == "conf":
                from utils.broker_profiles import BrokerConfigRefused
                try:
                    conf = generate_mosquitto_conf(profile)
                except BrokerConfigRefused as e:
                    self.ctx.dialog.msgbox("mosquitto.conf Refused", str(e))
                else:
                    self.ctx.dialog.msgbox(
                        "mosquitto.conf Preview",
                        conf,
                        width=70
                    )

            elif choice == "lan":
                self._toggle_lan_listener(name, profile, profiles)

            elif choice == "delete":
                if profile.is_active:
                    self.ctx.dialog.msgbox(
                        "Cannot Delete",
                        "Cannot delete the active profile.\n"
                        "Activate a different profile first."
                    )
                elif self.ctx.dialog.yesno("Confirm Delete", f"Delete profile '{name}'?"):
                    removed = profiles.pop(name)
                    if not self._save(profiles):
                        profiles[name] = removed      # the screen keeps the truth
                        continue
                    self.ctx.dialog.msgbox("Deleted", f"Profile '{name}' deleted.")
                    break

    def _save(self, profiles) -> bool:
        """THE save path for every profile change in this handler: the real
        result, said on failure (port review r2 M-1 — five call sites ignored
        save_profiles' False and showed 'Setup Complete'/'Activated' over a
        store that refused the write). Callers stop on False."""
        ok = save_profiles(profiles)
        if not ok:
            self.ctx.dialog.msgbox("Save Failed", self._save_failed_text())
        return ok

    @staticmethod
    def _save_failed_text() -> str:
        from utils.broker_profiles import profile_store_problem
        problem = profile_store_problem()
        why = (f"The profile store cannot be read ({problem}); MeshAnchor "
               "will not write over it. Open MQTT Broker Manager > Broker "
               "Profiles to move it aside." if problem else
               "Could not write the broker profile store (see the log).")
        return f"NOTHING was saved.\n\n{why}"

    def _offer_store_repair(self) -> None:
        """An unreadable store is said, with the in-app fix (MF018): move it
        aside (kept, never deleted) so setup can start fresh."""
        from utils.broker_profiles import (
            STORE_CORRUPT, move_unreadable_profile_store, profile_store_problem,
            profile_store_unloaded, _get_profiles_path,
        )
        problem = profile_store_problem()
        if not problem:
            unloaded = profile_store_unloaded()
            if unloaded:   # r3 L-4: never an unexplained empty/short list
                self.ctx.dialog.msgbox(
                    "Profiles Not Loaded",
                    f"{len(unloaded)} profile(s) in {_get_profiles_path()} do not "
                    f"load and are not shown: {', '.join(unloaded)}.\n\nThey are "
                    "kept untouched by every save (the log says why each was "
                    "skipped). Fix or remove them in that file.")
            return
        if not problem.startswith(STORE_CORRUPT):
            # r3 L-5: cannot ACCESS is not corrupt — moving a healthy store
            # aside would hide every profile; the fix is ownership
            self.ctx.dialog.msgbox(
                "Profile Store Not Accessible",
                f"The broker profile store cannot be opened:\n  {problem}\n\n"
                f"Nothing is saved until it can. Usually it was written under "
                f"sudo: sudo chown $USER: {_get_profiles_path()}")
            return
        if self.ctx.dialog.yesno(
                "Profile Store Unreadable",
                f"The broker profile store cannot be read:\n  {problem}\n\n"
                "Nothing can be saved over it. Move it aside (kept as "
                "broker_profiles.json.unreadable.N) and start fresh?",
                default_no=True):
            try:
                backup = move_unreadable_profile_store()
            except OSError as e:
                self.ctx.dialog.msgbox("Move Failed", f"Could not move it aside: {e}")
                return
            if backup is None:   # a symlinked store is the operator's (r3 L-6)
                self.ctx.dialog.msgbox(
                    "Not Moved",
                    f"{_get_profiles_path()} is a symlink or no longer corrupt "
                    "— left as it is. Fix the file it points to.")
                return
            self.ctx.dialog.msgbox(
                "Store Moved Aside",
                f"Kept as {backup}.\nDefault profiles will be created now.")

    @staticmethod
    def _listener_line(profile) -> str:
        """The profile SETTING only — never a reach claim (MeshForge r3 #1:
        this line said 'WiFi radios cannot reach it' under an installed LAN
        broker). Reach is _reach_lines / _installed_line, read from the file."""
        if profile.lan_listener:
            return "Profile setting: LAN listener ON (password required)"
        return "Profile setting: LAN listener OFF"

    @staticmethod
    def _installed_line(profile, installed=None, claim=None) -> str:
        """The INSTALLED listener, read from the file (review r1 #2) — the
        profile's lan_listener is only intent. Unobservable says UNKNOWN,
        never loopback (hfm #2). ``claim`` = port_claim(): who ELSE holds the
        port — a clash says so in every state; a read failure says UNKNOWN,
        never a clash."""
        from utils.broker_profiles import installed_listener, port_claim
        state, detail = installed if installed is not None else installed_listener()
        cstate, hits = claim if claim is not None else port_claim(profile.port)
        path, what = hits[0] if hits else ("", "")
        if state == "absent":
            if cstate == "clash":   # e.g. deploy_noc.sh's 01-meshanchor.conf owns the port
                return (f"Installed: no MeshAnchor broker config — but {path} "
                        f"already uses port {profile.port} ({what}); Install "
                        "on this port is refused")
            if cstate == "unknown":
                return (f"Installed: no MeshAnchor broker config — UNKNOWN "
                        f"whether port {profile.port} is free ({path} could "
                        f"not be checked: {what})")
            return "Installed: no MeshAnchor broker config yet"
        if state in ("unreadable", "unknown"):
            line = f"Installed: UNKNOWN ({detail})"
        else:
            line = ("Installed: LAN (every interface)" if state == "lan"
                    else "Installed: loopback only")
            if (state == "lan") != bool(profile.lan_listener):
                line += " — differs from the profile"
                if cstate == "clear":       # Install refuses otherwise (r3 N-2)
                    line += "; Install Mosquitto Config to apply the profile"
        if cstate == "clash":   # r2 I-3: bind addresses are not compared
            line += (f" — but {path} ALSO claims port {profile.port} ({what}): "
                     "mosquitto may not start (bind addresses not compared)")
        elif cstate == "unknown":
            line += (f" — {path} could not be checked ({what}): whether it "
                     f"also claims port {profile.port} is UNKNOWN")
        return line

    def _reach_lines(self, profile) -> list:
        """THE reach rule for every screen that tells the operator whether
        OTHER nodes can reach this box's broker (r2 #1: the Radio MQTT Setup
        screen said LOOPBACK ONLY from intent under 'Installed: LAN'). Read
        ONCE — the installed file and the port claim — and handed to the
        Installed line, so the two never disagree; intent never stands in."""
        from utils.broker_profiles import installed_listener, port_claim
        installed = installed_listener()
        claim = port_claim(profile.port)
        state, detail = installed
        cstate = claim[0]
        lines = [self._installed_line(profile, installed, claim)]
        if cstate == "clash" and state != "absent":
            lines += ["!! Another mosquitto config ALSO claims this port (above) — if",
                      "   both bind the same address the broker cannot start and nothing",
                      "   serves these commands. See Broker > Mosquitto Service (Running?)."]
        if state == "loopback":   # the FACT always (r4 I-2); the advice only when clear
            lines += ["!! The installed config listens on LOOPBACK ONLY — radios on other",
                      "   nodes cannot reach it."]
            if cstate == "clear":               # r3 N-2: Install refuses otherwise
                lines += ["   Turn on 'LAN listener' in this profile's menu, then",
                          "   Install Mosquitto Config again."]
        elif state == "absent":
            if cstate == "clash":   # the installed line named it
                lines += ["!! Port is claimed by another mosquitto config (above), not by",
                          "   this profile's — whether other nodes reach it, and with",
                          "   which login, is that file's: check it before using these."]
            elif cstate == "unknown":
                lines += ["!! No MeshAnchor broker config is installed, and whether another",
                          "   config serves this port is UNKNOWN (unchecked item above)."]
            else:
                lines += ["!! No MeshAnchor broker config is installed yet — nothing",
                          "   here serves these commands. Install Mosquitto Config first."]
        elif state in ("unknown", "unreadable"):
            lines += ["!! Whether other nodes can reach this broker is UNKNOWN —",
                      "   the installed config could not be read."]
        from utils.broker_exposure import exposure_lines
        return lines + exposure_lines(profile.port)

    def _toggle_lan_listener(self, name, profile, profiles) -> bool:
        """Flip a profile's LAN listener on the operator's Yes (grill S1).
        Returns True when the profile was saved in the new state. The running
        broker changes only when its config is (re)installed — said every
        time, never implied."""
        from utils.broker_profiles import listener_refusal
        target = not profile.lan_listener
        if target:
            probe = replace_profile(profile, lan_listener=True)
            refusal = listener_refusal(probe)
            if refusal:
                self.ctx.dialog.msgbox("LAN Listener Refused", refusal)
                return False
            question = (
                f"Turn ON the LAN listener for '{name}'?\n\n"
                f"mosquitto will accept connections on port {profile.port} "
                "from EVERY interface (WiFi radios on your LAN), with the "
                "profile's username and password. Plain TCP: the password "
                "crosses the LAN unencrypted.")
        else:
            question = (
                f"Turn OFF the LAN listener for '{name}'?\n\n"
                "Only programs on this box (and a meshtasticd radio here) "
                "will reach the broker; WiFi radios on the LAN will not.")
        if not self.ctx.dialog.yesno("LAN Listener", question, default_no=True):
            return False
        profile.lan_listener = target
        profiles[name] = profile
        ok = save_profiles(profiles)
        self.ctx.report_action(
            ok,
            "LAN Listener",
            f"Profile '{name}': {self._listener_line(profile)}.\n\n"
            "The running broker is unchanged until you Install Mosquitto "
            "Config again and restart mosquitto.",
            "Save Failed",
            "The LAN listener setting was NOT saved. " + self._save_failed_text(),
        )
        if not ok:
            profile.lan_listener = not target
        return ok

    def _setup_private_broker(self):
        """Guided setup for MeshAnchor private broker."""
        installed, msg = check_mosquitto_installed()

        if not installed:
            self.ctx.dialog.msgbox(
                "Mosquitto Required",
                f"{msg}\n\nAfter installing, re-run this setup."
            )
            if self.ctx.dialog.yesno(
                "Install Now?",
                "Attempt to install mosquitto?\n\n"
                "This requires an internet connection."
            ):
                self._install_mosquitto()
            return

        channel = self.ctx.dialog.inputbox(
            "Channel Name",
            "Meshtastic channel for this broker:\n\n"
            "  LongFast    (default Meshtastic)\n"
            "  ShortTurbo  (short range, high speed)\n"
            "  YourChannel (custom name)\n\n"
            "Must match your radio's primary channel.",
            init="LongFast"
        )
        if not channel:
            return

        region = self.ctx.dialog.inputbox(
            "Region",
            "Meshtastic region code:\n\n"
            "  US      (902-928 MHz)\n"
            "  EU_868  (863-870 MHz)\n"
            "  ANZ     (915-928 MHz)\n"
            "  Other supported regions as configured",
            init="US"
        )
        if not region:
            return

        username = self.ctx.dialog.inputbox(
            "MQTT Username",
            "Username for broker authentication:\n\n"
            "This is used by MeshAnchor and your gateway\n"
            "nodes to connect to the private broker.",
            init="meshanchor"
        )
        if not username:
            return

        from utils.broker_profiles import generate_password
        default_pw = generate_password(12)

        # Masked, and the generated one never rides argv (`ps`): blank takes it.
        typed = blank_secret(self.ctx.dialog.passwordbox(
            "MQTT Password",
            "Password for broker authentication:\n\n"
            "Type your own, or leave blank to use a generated\n"
            "random one. The last screen shows it, in the\n"
            "commands that set up your radio."))
        if typed is None:
            return
        password = typed or default_pw

        profile = create_private_profile(
            name="meshanchor_private",
            channel=channel,
            region=region,
            username=username,
            password=password,
        )

        profiles = load_profiles()
        prev = profiles.get("meshanchor_private")
        if prev is not None:   # a re-run keeps an earlier LAN choice
            profile.lan_listener = bool(prev.lan_listener)
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        profiles["meshanchor_private"] = profile
        if not self._save(profiles):
            return      # never install a password the store did not record

        if os.geteuid() == 0:
            if self.ctx.dialog.yesno(
                "Install Config",
                "Install mosquitto configuration now?\n\n"
                "This will create:\n"
                "  /etc/mosquitto/conf.d/meshanchor.conf\n"
                "  /etc/mosquitto/meshanchor_passwd\n"
                "  /etc/mosquitto/meshanchor_acl\n\n"
                "And restart mosquitto."
            ):
                self._install_broker_config(profile)
        else:
            self.ctx.dialog.msgbox(
                "Manual Install Required",
                "Run MeshAnchor with sudo to install broker config,\n"
                "or manually create the mosquitto configuration.\n\n"
                "Use 'View mosquitto.conf' to see the template."
            )

        cmds = get_meshtastic_mqtt_setup_commands(profile)
        self.ctx.dialog.msgbox(
            "Setup Complete",
            f"Private broker profile created and activated!\n\n"
            f"Broker: localhost:{profile.port}\n"
            f"User: {username}\n"
            f"Channel: {channel}\n"
            f"Region: {region}\n"
            + "\n".join([self._listener_line(profile)] + self._reach_lines(profile))
            + "\n\n"
            f"Configure your Meshtastic radio:\n\n{cmds}",
            width=70
        )

        self._apply_profile_to_mqtt(profile)

    def _setup_public_broker(self):
        """Quick setup for Meshtastic public broker."""
        region = self.ctx.dialog.inputbox(
            "Region",
            "Meshtastic region:\n\n  US, EU_868, ANZ, etc.",
            init="US"
        )
        if not region:
            return

        channel = self.ctx.dialog.inputbox(
            "Channel",
            "Channel to monitor:\n\n  LongFast (default, highest traffic)",
            init="LongFast"
        )
        if not channel:
            return

        profile = create_public_profile(region=region, channel=channel)

        profiles = load_profiles()
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        profiles["meshtastic_public"] = profile
        if not self._save(profiles):
            return

        self.ctx.dialog.msgbox(
            "Public Broker Set",
            f"Configured for Meshtastic public broker.\n\n"
            f"Broker: mqtt.meshtastic.org:8883 (TLS)\n"
            f"Channel: {channel}\n"
            f"Region: {region}\n\n"
            "This is read-only nodeless monitoring.\n"
            "No local radio needed.\n\n"
            "Public broker enforces zero-hop policy\n"
            "(downlinked messages don't re-enter mesh)."
        )

        self._apply_profile_to_mqtt(profile)

    def _setup_custom_broker(self):
        """Guided setup for a custom MQTT broker."""
        name = self.ctx.dialog.inputbox(
            "Profile Name", "Name for this broker profile:", init="my_broker")
        if not name:
            return

        host = self.ctx.dialog.inputbox(
            "Broker Host",
            "MQTT broker hostname or IP:\n\n"
            "Examples:\n  mqtt.example.com\n  192.168.1.100\n  gt.wildc.net",
        )
        if not host:
            return

        port = self.ctx.dialog.inputbox(
            "Port",
            "MQTT port:\n\n  1883 = Plain TCP\n  8883 = TLS encrypted",
            init="1883"
        )
        if not port or not port.isdigit():
            return
        if not 1 <= int(port) <= 65535:
            # BrokerProfile refuses it at construction — say so here, before
            # the remaining prompts, never as a crash dialog (r1 #5)
            self.ctx.dialog.msgbox("Invalid Port",
                                   f"Port {port} is out of range (1-65535). Nothing saved.")
            return

        username = self.ctx.dialog.inputbox(
            "Username", "MQTT username (blank for anonymous):")

        password = ""
        if username:
            # Esc or blank = no password, as before
            password = blank_secret(
                self.ctx.dialog.passwordbox("Password", "MQTT password:")) or ""

        region = self.ctx.dialog.inputbox(
            "Region", "Meshtastic region code:", init="US") or "US"

        channel = self.ctx.dialog.inputbox(
            "Channel", "Meshtastic channel name:", init="LongFast") or "LongFast"

        root_topic = self.ctx.dialog.inputbox(
            "Root Topic",
            "MQTT root topic (must end in /e):\n\n"
            "  msh/{region}/2/e  (standard)\n"
            "  msh/2/e          (a local radio with no region prefix)",
            init=f"msh/{region}/2/e"
        ) or f"msh/{region}/2/e"

        # S2 (grill 2026-11-03): a password over plain TCP to a broker off
        # this box ASKS, default No — not a refusal
        from utils.broker_profiles import is_loopback_host
        use_tls = int(port) == 8883          # the one TLS rule for this flow
        if password and not use_tls and not is_loopback_host(host) and \
                not self.ctx.dialog.yesno(
                    "Password Sent Unencrypted",
                    f"TLS is off (port {port}), so this profile sends your MQTT "
                    f"password unencrypted to {host}:{port} — anyone on the path "
                    "can read it.\n\nSave anyway?\n\n"
                    "No = nothing saved (use port 8883 for TLS).",
                    default_no=True):
            return

        profile = create_custom_profile(
            name=name,
            host=host,
            port=int(port),
            username=username or "",
            password=password,
            use_tls=use_tls,
            root_topic=root_topic,
            channel=channel,
            region=region,
        )

        profiles = load_profiles()
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        profiles[name] = profile
        if not self._save(profiles):
            return

        self.ctx.dialog.msgbox(
            "Custom Broker Saved",
            f"Profile '{name}' created and activated.\n\n"
            f"Broker: {host}:{port}\n"
            f"Channel: {channel}\n"
            f"Topic: {profile.topic_filter}"
        )

        self._apply_profile_to_mqtt(profile)

    def _mosquitto_service_menu(self):
        """Manage the local mosquitto service."""
        while True:
            installed, inst_msg = check_mosquitto_installed()
            running, run_msg = check_mosquitto_running()

            if not installed:
                choices = [
                    ("install", "Install Mosquitto"),
                    ("back", "Back"),
                ]
                subtitle = f"Status: {inst_msg}"
            else:
                status = "Running" if running else "Stopped"
                choices = [
                    ("status", f"Status: {status}"),
                    ("start", "Start Mosquitto"),
                    ("stop", "Stop Mosquitto"),
                    ("restart", "Restart Mosquitto"),
                    ("enable", "Enable at Boot"),
                    ("logs", "View Logs"),
                    ("test", "Test Connection"),
                    ("back", "Back"),
                ]
                subtitle = f"Mosquitto: {status}"

            choice = self.ctx.dialog.menu("Mosquitto Service", subtitle, choices)

            if choice is None or choice == "back":
                break

            if choice == "install":
                self._install_mosquitto()
            elif choice == "status":
                self._show_mosquitto_status()
            elif choice == "start":
                self._mosquitto_action("start")
            elif choice == "stop":
                self._mosquitto_action("stop")
            elif choice == "restart":
                success, msg = restart_mosquitto()
                self.ctx.dialog.msgbox("Restart" if success else "Error", msg)
            elif choice == "enable":
                success, msg = enable_mosquitto_at_boot()
                self.ctx.dialog.msgbox("Enabled" if success else "Error", msg)
            elif choice == "logs":
                self._show_mosquitto_logs()
            elif choice == "test":
                self._test_mosquitto_connection()

    def _install_mosquitto(self):
        """Install mosquitto via apt."""
        if os.geteuid() != 0:
            self.ctx.dialog.msgbox(
                "Root Required",
                "Run MeshAnchor with sudo to install packages.\n\n"
                "Or install manually:\n"
                "  sudo apt install mosquitto mosquitto-clients"
            )
            return

        if not self.ctx.dialog.yesno(
            "Install Mosquitto",
            "Install mosquitto MQTT broker?\n\n"
            "This will run:\n  apt-get install -y mosquitto mosquitto-clients\n"
            "(an existing mosquitto config file is kept)"
        ):
            return

        self.ctx.dialog.infobox("Installing",
                                "Installing mosquitto (this can take a few minutes)...")

        from utils.apt_packages import apt_install
        ok, out = apt_install("mosquitto", "mosquitto-clients")
        if ok:
            self.ctx.dialog.msgbox(
                "Installed",
                "Mosquitto installed successfully.\n\n"
                "Use 'Setup Private Broker' to configure it."
            )
        else:
            self.ctx.dialog.msgbox(
                "Install Failed",
                f"apt-get install failed:\n{out[-500:]}"
            )

    def _install_broker_config(self, profile):
        """Install mosquitto config for a profile."""
        from utils.broker_profiles import installed_listener
        state, detail = installed_listener()
        # an unobservable install may be LAN — ask then too
        now = ({"lan": f"listens on the LAN ({detail})"}.get(state)
               or f"could not be read ({detail}) — it may listen on the LAN")
        if state in ("lan", "unknown", "unreadable") and not profile.lan_listener \
                and not self.ctx.dialog.yesno(
                "Broker Leaves the LAN",
                f"The installed broker {now}. This "
                f"profile's config listens on loopback only, so after the "
                f"restart radios and gateways on OTHER boxes lose MQTT.\n\n"
                f"Install anyway?\n\nNo = nothing written. To keep the LAN, "
                f"turn on 'LAN listener' in the profile first.",
                default_no=True):
            return
        success, msg = install_mosquitto_config(profile)

        if success:
            self.ctx.dialog.msgbox("Config Installed", msg)
            if self.ctx.dialog.yesno(
                "Restart Mosquitto",
                "Restart mosquitto to apply the new configuration?"
            ):
                rsuccess, rmsg = restart_mosquitto()
                self.ctx.dialog.msgbox("Restarted" if rsuccess else "Error", rmsg)
        else:
            self.ctx.dialog.msgbox("Error", msg)

    def _show_mosquitto_status(self):
        """Show detailed mosquitto status."""
        lines = ["MOSQUITTO STATUS", "=" * 40, ""]

        installed, inst_msg = check_mosquitto_installed()
        lines.append(f"Installed: {'Yes' if installed else 'No'}")

        if installed:
            running, run_msg = check_mosquitto_running()
            lines.append(f"Running: {'Yes' if running else 'No'}")

            # FIRST, above systemd's lines: a box clips from the bottom (r1 I-1)
            from utils.broker_exposure import exposure_lines
            active = get_active_profile()
            port = (active.port if active
                    and active.broker_type == BrokerType.PRIVATE.value else 1883)
            lines += ["", "WHO CAN GET IN:"]
            lines += exposure_lines(port, claim_shown=False)

            try:
                result = subprocess.run(
                    ["systemctl", "status", "mosquitto", "--no-pager", "-l"],
                    capture_output=True, text=True, timeout=10
                )
                status_lines = result.stdout.strip().split('\n')[:8]
                lines.append("")
                lines.append("SYSTEMD STATUS:")
                lines.extend(f"  {l}" for l in status_lines)
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass

            from utils import mosquitto_conf_scan as _scan   # ONE path (hfm #5)
            state, detail = _scan.installed_listener(_scan.MESHANCHOR_CONF_PATH)
            shown = {"absent": "Not installed",     # unreadable: e.g. a dangling link
                     "unreadable": f"UNKNOWN ({detail})"}.get(state, "Installed")
            lines.append("")
            lines.append(f"MeshAnchor config: {shown}")

        self.ctx.dialog.textbox("Mosquitto Status", "\n".join(lines), width=72)

    def _mosquitto_action(self, action: str):
        """Start/stop mosquitto service."""
        if os.geteuid() != 0:
            self.ctx.dialog.msgbox("Root Required", f"Run MeshAnchor with sudo to {action} services.")
            return

        try:
            result = subprocess.run(
                ["systemctl", action, "mosquitto"],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                self.ctx.dialog.msgbox(action.title(), f"Mosquitto {action}ed successfully.")
            else:
                self.ctx.dialog.msgbox(
                    "Error", f"Failed to {action} mosquitto:\n{result.stderr.strip()}")
        except subprocess.TimeoutExpired:
            self.ctx.dialog.msgbox("Timeout", "Command timed out.")
        except FileNotFoundError:
            self.ctx.dialog.msgbox("Error", "systemctl not found.")

    def _show_mosquitto_logs(self):
        """Show recent mosquitto logs."""
        try:
            result = subprocess.run(
                ["journalctl", "-u", "mosquitto", "-n", "30", "--no-pager"],
                capture_output=True, text=True, timeout=10
            )
            if result.stdout:
                self.ctx.dialog.msgbox(
                    "Mosquitto Logs (last 30 lines)", result.stdout, width=76)
            else:
                self.ctx.dialog.msgbox("No Logs", "No mosquitto log entries found.")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            self.ctx.dialog.msgbox("Error", "Could not retrieve logs.")

    def _test_mosquitto_connection(self):
        """Test MQTT connection to the active broker."""
        profiles = load_profiles()
        active = get_active_profile(profiles)

        if not active:
            self.ctx.dialog.msgbox(
                "No Active Profile",
                "No broker profile is active.\nSet up a broker profile first."
            )
            return

        self.ctx.dialog.infobox("Testing", f"Connecting to {active.host}:{active.port}...")

        try:
            cmd = [
                "mosquitto_pub",
                "-h", active.host,
                "-p", str(active.port),
                "-t", "meshanchor/test",
                "-m", "MeshAnchor connection test",
            ]
            if active.username:
                cmd.extend(["-u", active.username])
            if active.password:
                cmd.extend(["-P", active.password])

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)

            if result.returncode == 0:
                self.ctx.dialog.msgbox(
                    "Connection OK",
                    f"Successfully connected to {active.host}:{active.port}\n\n"
                    f"Published test message to meshanchor/test topic."
                )
            else:
                self.ctx.dialog.msgbox(
                    "Connection Failed",
                    f"Could not connect to {active.host}:{active.port}\n\n"
                    f"Error: {scrub_secret(result.stderr, active.password).strip()}\n\n"
                    "Check:\n"
                    "  1. Mosquitto is running\n"
                    "  2. Credentials are correct\n"
                    "  3. Firewall allows port " + str(active.port)
                )
        except FileNotFoundError:
            self.ctx.dialog.msgbox(
                "Tool Missing",
                "mosquitto_pub not found.\n\n"
                "Install: sudo apt install mosquitto-clients"
            )
        except subprocess.TimeoutExpired:
            self.ctx.dialog.msgbox(
                "Connection Timeout",
                f"Connection to {active.host}:{active.port} timed out."
            )

    def _radio_mqtt_setup(self):
        """Show Meshtastic radio MQTT configuration commands."""
        profiles = load_profiles()
        active = get_active_profile(profiles)

        if not active:
            self.ctx.dialog.msgbox(
                "No Active Profile",
                "No broker profile is active.\nSet up a broker profile first."
            )
            return

        cmds = get_meshtastic_mqtt_setup_commands(active)

        lines = [
            "MESHTASTIC RADIO MQTT SETUP",
            "=" * 50,
            "",
            f"Active Profile: {active.display_name}",
            f"Broker: {active.host}:{active.port}",
        ]
        if active.broker_type == BrokerType.PRIVATE.value:
            # SEC-3/B: these commands are for OTHER nodes' radios — say what
            # the INSTALLED broker lets them reach, before the commands
            lines += [""] + self._reach_lines(active)
        lines += [
            "",
            "Run these commands on each gateway node to connect",
            "the radio to your MQTT broker:",
            "",
            cmds,
            "",
            "IMPORTANT NOTES:",
            "- The radio connects to the broker directly via WiFi",
            "- Set mqtt.address to the broker's LAN IP (not localhost)",
            "- Enable uplink on channels you want to bridge",
            "- Enable downlink to receive MQTT messages on mesh",
            "",
            "For private brokers: do NOT use the default AQ== key",
            "on your mesh channel. Use a custom PSK for security.",
        ]

        self.ctx.dialog.msgbox("Radio MQTT Setup", "\n".join(lines), width=70)

    def _apply_profile_to_mqtt(self, profile):
        """Apply a broker profile to the MQTT subscriber configuration."""
        from handlers.mqtt import load_mqtt_config, save_mqtt_config

        from monitoring import mqtt_settings
        existing = load_mqtt_config()
        intent = {**profile.to_intent(),
                  'auto_start': existing.get('auto_start', False),
                  'auto_start_telemetry': existing.get('auto_start_telemetry', True)}
        errs = mqtt_settings.validate(intent)
        if errs:
            # refuse at the boundary, naming the field (MQTT-CFG) — a profile
            # whose root/channel cannot be subscribed is not "applied"
            self.ctx.dialog.msgbox(
                "Not Applied",
                f"Broker profile '{profile.name}' was saved but NOT applied to "
                "the MQTT subscriber:\n\n" + "\n".join(errs))
            return

        ok = save_mqtt_config(intent)
        if ok:
            logger.info("Applied broker profile '%s' to MQTT subscriber config", profile.name)
        else:
            logger.error(
                "Failed to write MQTT subscriber config for broker profile '%s'",
                profile.name,
            )
            self.ctx.report_action(
                False,
                "Applied", "",  # success path unreachable; ok is always False here
                "Apply Failed",
                "Could not write the MQTT subscriber config to disk — "
                "the broker profile was saved but NOT applied to the subscriber.",
            )
