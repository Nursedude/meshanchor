"""
MeshAnchor MQTT Broker Profiles

Provides broker configuration templates following Meshtastic MQTT conventions:
- MeshAnchor Private Broker (localhost mosquitto, custom PSK)
- Meshtastic Public Broker (mqtt.meshtastic.org)
- Custom Broker (user-defined)

Also generates mosquitto.conf files for the private broker mode, enabling
MeshAnchor to act as its own MQTT broker for bridging:

    Meshtastic LF -> Private Broker -> RNS Gateway -> Meshtastic ST

Topic structure follows Meshtastic conventions:
    msh/{region}/2/e/{channel}/!{node_id}   (encrypted protobuf)
    msh/{region}/2/json/{channel}/!{node_id} (JSON, if enabled)

See: https://meshtastic.org/docs/software/integrations/mqtt/
"""

import ipaddress
import json
import logging
import os
import pwd
import secrets
import string
import subprocess
from dataclasses import dataclass, field, asdict, replace
from enum import Enum
from pathlib import Path
from typing import Optional, Dict, Any, Tuple, List

from utils.mqtt_defaults import (
    MESHTASTIC_PUBLIC_BROKER,
    MESHTASTIC_PUBLIC_KEY,
    MESHTASTIC_PUBLIC_PASSWORD,
    MESHTASTIC_PUBLIC_PORT,
    MESHTASTIC_PUBLIC_USERNAME,
)

from utils.paths import get_real_user_home, atomic_write_text, path_present
from utils.service_check import check_service as _check_service, apply_config_and_restart as _apply_config_and_restart, enable_service as _enable_service

logger = logging.getLogger(__name__)


class BrokerType(Enum):
    """Broker profile types."""
    PRIVATE = "private"    # MeshAnchor-managed mosquitto
    PUBLIC = "public"      # mqtt.meshtastic.org
    CUSTOM = "custom"      # User-defined broker


@dataclass
class BrokerProfile:
    """MQTT broker configuration profile.

    Follows Meshtastic MQTT conventions for topic structure,
    authentication, and encryption settings.
    """
    name: str
    broker_type: str  # BrokerType value as string for JSON serialization
    host: str
    port: int
    username: str = ""
    password: str = ""
    use_tls: bool = False
    root_topic: str = "msh/US/2/e"
    channel: str = "LongFast"
    encryption_key: str = "AQ=="  # Default Meshtastic key (NOT recommended for private)
    region: str = "US"
    json_enabled: bool = True
    uplink_enabled: bool = True
    downlink_enabled: bool = True
    # Private broker specific
    allow_anonymous: bool = False
    acl_enabled: bool = True
    # SEC-3/B (twin of MeshForge 7ee1201c): the generated listener binds
    # loopback unless the operator turned this on for a WiFi radio. A store
    # written before the field existed loads False = loopback.
    lan_listener: bool = False
    # Metadata
    description: str = ""
    is_active: bool = False

    def __post_init__(self):
        # Values the author cannot have meant are refused at the parse
        # boundary (hfm #3) — never a truthy "false" LAN listener or a port
        # string carrying extra config lines. load_profiles() logs and skips
        # a TypeError entry; save_profiles carries it through untouched
        # (_read_store) and an unreadable store refuses saves.
        for f in ("lan_listener", "allow_anonymous", "acl_enabled"):
            if not isinstance(getattr(self, f), bool):
                raise TypeError(f"{f} must be true/false, got "
                                f"{type(getattr(self, f)).__name__}")
        for f in ("name", "broker_type", "host", "username", "password"):
            if not isinstance(getattr(self, f), str):
                raise TypeError(f"{f} must be text, got "
                                f"{type(getattr(self, f)).__name__}")
        if (isinstance(self.port, bool) or not isinstance(self.port, int)
                or not 1 <= self.port <= 65535):
            raise TypeError("port must be an integer 1-65535")

    @property
    def topic_filter(self) -> str:
        """Build MQTT topic filter string for subscription."""
        return f"{self.root_topic}/{self.channel}/#"

    @property
    def json_topic_filter(self) -> str:
        """Build JSON topic filter (parallel to encrypted topic)."""
        json_root = self.root_topic.replace("/e", "/json")
        return f"{json_root}/{self.channel}/#"

    @property
    def display_name(self) -> str:
        """Human-readable display name."""
        if self.broker_type == BrokerType.PRIVATE.value:
            return f"Private: {self.name}"
        elif self.broker_type == BrokerType.PUBLIC.value:
            return f"Public: {self.host}"
        return f"Custom: {self.name} ({self.host})"

    def to_mqtt_config(self) -> Dict[str, Any]:
        """Convert to MQTTNodelessSubscriber config format."""
        return {
            "broker": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "root_topic": self.root_topic,
            "channel": self.channel,
            "key": self.encryption_key,
            "use_tls": self.use_tls,
            "auto_reconnect": True,
            "reconnect_delay": 2 if is_loopback_host(self.host) else 5,
            "max_reconnect_delay": 30 if is_loopback_host(self.host) else 60,
        }

    def to_intent(self) -> Dict[str, Any]:
        """The saved-settings INTENT (monitoring.mqtt_settings) for this
        profile — a direct field map, so nothing is parsed back out of a
        topic string. The JSON leg is derived by the owner (a local broker
        listens on every channel). TLS reads "auto" when it matches the port."""
        return {
            "broker": self.host,
            "port": self.port,
            "tls": "auto" if self.use_tls == (self.port == 8883) else self.use_tls,
            "username": self.username or "",
            "password": self.password or "",
            "root_topic": self.root_topic,
            "channel": self.channel,
            "key": self.encryption_key or "AQ==",
        }

    def to_meshtastic_cli_args(self) -> List[str]:
        """Generate meshtastic CLI args to configure the radio's MQTT module.

        Returns list of --set arguments for the meshtastic CLI.
        """
        args = [
            "--set", "mqtt.enabled", "true",
            "--set", "mqtt.address", self.host,
        ]
        if self.username:
            args.extend(["--set", "mqtt.username", self.username])
        if self.password:
            args.extend(["--set", "mqtt.password", self.password])
        if self.root_topic != "msh":
            args.extend(["--set", "mqtt.root", self.root_topic.split("/")[0]])
        args.extend([
            "--set", "mqtt.encryption_enabled", "true",
            "--set", "mqtt.json_enabled", str(self.json_enabled).lower(),
            "--set", "mqtt.tls_enabled", str(self.use_tls).lower(),
        ])
        return args


def generate_password(length: int = 16) -> str:
    """Generate a secure random password for MQTT authentication."""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


# =============================================================================
# Profile Factory Functions
# =============================================================================

def create_private_profile(
    name: str = "meshanchor",
    channel: str = "LongFast",
    region: str = "US",
    username: str = "meshanchor",
    password: str = "",
) -> BrokerProfile:
    """Create a MeshAnchor private broker profile.

    This is the recommended setup for bridging Meshtastic <-> RNS.
    Runs mosquitto locally with authentication and proper ACLs.

    IMPORTANT: Do NOT use the default Meshtastic key (AQ==) on private brokers.
    This generates a random password if none is provided.

    Args:
        name: Profile name
        channel: Meshtastic channel name
        region: Region code (US, EU_868, etc.)
        username: MQTT username
        password: MQTT password (generated if empty)
    """
    if not password:
        password = generate_password()

    return BrokerProfile(
        name=name,
        broker_type=BrokerType.PRIVATE.value,
        host="localhost",
        port=1883,
        username=username,
        password=password,
        use_tls=False,  # Localhost doesn't need TLS
        root_topic=f"msh/{region}/2/e",
        channel=channel,
        encryption_key="AQ==",  # Meshtastic default - radio handles encryption
        region=region,
        json_enabled=True,
        uplink_enabled=True,
        downlink_enabled=True,
        allow_anonymous=False,
        acl_enabled=True,
        description=(
            "MeshAnchor private broker (localhost mosquitto). "
            "Authenticated access, ACL-controlled topics. "
            "Ideal for Meshtastic <-> RNS gateway bridging."
        ),
    )


def create_public_profile(
    region: str = "US",
    channel: str = "LongFast",
) -> BrokerProfile:
    """Create a Meshtastic public broker profile.

    Connects to mqtt.meshtastic.org for nodeless monitoring.
    Uses default Meshtastic credentials and encryption key.

    Note: Public broker enforces zero-hop policy (messages don't
    propagate further into the mesh from MQTT downlink).
    """
    return BrokerProfile(
        name="Meshtastic Public",
        broker_type=BrokerType.PUBLIC.value,
        host=MESHTASTIC_PUBLIC_BROKER,
        port=MESHTASTIC_PUBLIC_PORT,
        username=MESHTASTIC_PUBLIC_USERNAME,
        password=MESHTASTIC_PUBLIC_PASSWORD,
        use_tls=True,
        root_topic=f"msh/{region}/2/e",
        channel=channel,
        encryption_key=MESHTASTIC_PUBLIC_KEY,
        region=region,
        json_enabled=False,  # Public broker mainly uses encrypted protobuf
        uplink_enabled=False,  # Read-only monitoring
        downlink_enabled=False,
        allow_anonymous=False,
        acl_enabled=False,
        description=(
            "Meshtastic public broker (mqtt.meshtastic.org). "
            "Nodeless monitoring - observe the mesh without local radio. "
            "Read-only, zero-hop policy enforced."
        ),
    )


def create_custom_profile(
    name: str,
    host: str,
    port: int = 1883,
    username: str = "",
    password: str = "",
    use_tls: bool = False,
    root_topic: str = "msh/US/2/e",
    channel: str = "LongFast",
    region: str = "US",
) -> BrokerProfile:
    """Create a custom broker profile.

    For users running their own MQTT infrastructure or connecting
    to community/regional brokers.
    """
    return BrokerProfile(
        name=name,
        broker_type=BrokerType.CUSTOM.value,
        host=host,
        port=port,
        username=username,
        password=password,
        use_tls=use_tls,
        root_topic=root_topic,
        channel=channel,
        encryption_key="AQ==",
        region=region,
        json_enabled=True,
        uplink_enabled=True,
        downlink_enabled=True,
        allow_anonymous=not username,
        acl_enabled=False,
        description=f"Custom broker at {host}:{port}",
    )


# =============================================================================
# Mosquitto Configuration Generator
# =============================================================================

MOSQUITTO_CONF_TEMPLATE = """\
# MeshAnchor Private MQTT Broker Configuration
# Generated by MeshAnchor broker profile manager
#
# Meshtastic MQTT topic convention:
#   msh/{{region}}/2/e/{{channel}}/!{{node_id}}   (encrypted protobuf)
#   msh/{{region}}/2/json/{{channel}}/!{{node_id}} (JSON)
#
# See: https://meshtastic.org/docs/software/integrations/mqtt/

# =============================================================================
# Listeners
# =============================================================================

# Plain TCP listener. {listener_note}
# The address goes ON the listener line (mosquitto 2.x deprecates the old
# bind_address option, which never addressed this listener line).
listener {listener_spec}
protocol mqtt

# =============================================================================
# Authentication
# =============================================================================

# Require username/password (recommended for private brokers)
allow_anonymous {allow_anonymous}

# Password file (generated with mosquitto_passwd)
{password_file_line}

# =============================================================================
# Access Control
# =============================================================================

# ACL file for topic-level permissions
{acl_file_line}

# =============================================================================
# Persistence — owned by the main /etc/mosquitto/mosquitto.conf
# =============================================================================
# Debian/RPi OS's stock main config already sets persistence and
# persistence_location before include_dir; setting persistence_location again
# here stops mosquitto (rc 3 "Duplicate persistence_location", measured
# 2026-12-04, 2.0.21). This file sets neither.

# =============================================================================
# Logging
# =============================================================================

log_dest syslog
log_type warning
log_type error
log_type notice

# =============================================================================
# Connection limits
# =============================================================================

# Max connections (adjust based on mesh size)
max_connections 100

# Keepalive timeout (seconds)
max_keepalive 120

# Max queued messages per client
max_queued_messages 1000

# Max message size (Meshtastic packets are small, 256 bytes typical)
message_size_limit 4096
"""

MOSQUITTO_ACL_TEMPLATE = """\
# MeshAnchor MQTT Broker ACL
# Generated by MeshAnchor broker profile manager
#
# Controls which users can read/write which topics.
# Topic pattern: msh/{{region}}/2/e/{{channel}}/!{{node_id}}

# =============================================================================
# MeshAnchor user - full access to mesh topics
# =============================================================================
user {username}
topic readwrite msh/#
topic readwrite meshanchor/#
topic read $SYS/#

# =============================================================================
# Meshtastic gateway nodes - access to their channel topics
# =============================================================================
# Add gateway node users here:
# user gateway1
# topic readwrite msh/{region}/2/e/{channel}/#
# topic readwrite msh/{region}/2/json/{channel}/#

# =============================================================================
# Read-only monitoring users
# =============================================================================
# user monitor
# topic read msh/#
# topic read $SYS/#
"""


#: THE installed config path — install writes it, installed_listener reads it
MESHANCHOR_CONF_PATH = Path("/etc/mosquitto/conf.d/meshanchor.conf")


def installed_listener(path: Path = MESHANCHOR_CONF_PATH) -> Tuple[str, str]:
    """What the INSTALLED meshanchor.conf listens on, read from the file.

    The profile's ``lan_listener`` is INTENT; this is the installed fact
    (a pre-SEC-3/B file, or a toggle not yet installed, differ). Returns
    (state, detail): "loopback" | "lan" | "absent" | "unreadable" |
    "unknown" (no listener line). Any address-less or non-loopback
    listener = "lan". It reads this one file only — other conf.d files can
    add listeners of their own.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return "absent", str(path)
    except OSError as e:
        return "unreadable", f"{path}: {type(e).__name__}"
    lines = []
    for raw in text.splitlines():
        tok = raw.split("#", 1)[0].split()
        if tok and tok[0] == "listener":
            lines.append(tok)
    if not lines:
        return "unknown", f"no listener line in {path}"
    detail = "; ".join(" ".join(t) for t in lines)
    for tok in lines:
        if len(tok) < 3:
            return "lan", detail            # no address = every interface
        addr = tok[2]
        if addr.startswith("/"):
            continue                        # unix socket: this box only
        if not is_loopback_host(addr):
            return "lan", detail
    return "loopback", detail


def sibling_listeners(port: int, conf_dir: Optional[Path] = None) -> List[Tuple[str, str]]:
    """OTHER conf.d files that already claim ``port`` — (path, line) pairs.

    mosquitto loads every conf.d/*.conf: a second listener on the same port
    stops the broker ("Address already in use"). scripts/deploy_noc.sh
    installs 01-meshanchor.conf with `listener 1883 127.0.0.1`, so on those
    boxes Install + restart took a working broker down (port review r2 M-3,
    reproduced). Matches `listener <port> …` and the legacy `port <port>`.
    An unreadable file is reported as a line too — unknown is not clear.
    """
    conf_dir = conf_dir or MESHANCHOR_CONF_PATH.parent
    hits: List[Tuple[str, str]] = []
    try:
        files = sorted(conf_dir.glob("*.conf"))
    except OSError as e:
        return [(str(conf_dir), f"unreadable ({type(e).__name__})")]   # unknown ≠ clear
    for f in files:
        if f.name == MESHANCHOR_CONF_PATH.name:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            hits.append((str(f), f"unreadable ({type(e).__name__})"))
            continue
        for raw in text.splitlines():
            tok = raw.split("#", 1)[0].split()
            if len(tok) >= 2 and tok[0] in ("listener", "port") and tok[1] == str(port):
                hits.append((str(f), " ".join(tok)))
    return hits


class BrokerConfigRefused(ValueError):
    """A broker config MeshAnchor will not write (grill S1)."""


def listener_refusal(profile: BrokerProfile) -> Optional[str]:
    """Why this profile's broker config is refused, or None.

    THE one rule (grill S1, operator 2026-11-03): a LAN listener without
    authentication is refused — anonymous, or a missing username/password.
    Loopback-only anonymous is allowed (only this box can connect).
    """
    if not profile.lan_listener:
        return None
    if profile.allow_anonymous:
        return ("Refused: a LAN listener with anonymous access lets anyone "
                "on the network read and inject mesh traffic. Turn anonymous "
                "off (set a username and password), or keep the listener on "
                "loopback.")
    if not (profile.username or "").strip() or not (profile.password or "").strip():
        return ("Refused: a LAN listener needs a username AND a password. "
                "Set both, or keep the listener on loopback.")
    return None


def generate_mosquitto_conf(profile: BrokerProfile) -> str:
    """Generate mosquitto.conf content for a private broker profile.

    Args:
        profile: BrokerProfile with private broker settings

    Returns:
        String content for mosquitto.conf

    Raises:
        BrokerConfigRefused: listener_refusal() names a reason.
    """
    allow_anon = "true" if profile.allow_anonymous else "false"

    if profile.allow_anonymous:
        password_file_line = "# password_file not needed (anonymous access)"
        acl_file_line = "# acl_file not needed (anonymous access)"
    else:
        password_file_line = "password_file /etc/mosquitto/meshanchor_passwd"
        acl_file_line = "acl_file /etc/mosquitto/meshanchor_acl"

    refusal = listener_refusal(profile)
    if refusal:
        raise BrokerConfigRefused(refusal)
    if profile.lan_listener:
        listener_spec = f"{profile.port}"
        listener_note = ("LAN listener ON (operator choice, for WiFi radios): "
                         "every interface, password required.")
    else:
        # "localhost" binds 127.0.0.1 AND ::1 — mosquitto's own default
        # (measured 2026-12-04, mosquitto 2.0.21, MeshForge 7ee1201c)
        listener_spec = f"{profile.port} localhost"
        listener_note = ("Loopback only (this box). Turn on the LAN listener "
                         "in MeshAnchor's Broker Manager for a WiFi radio.")

    return MOSQUITTO_CONF_TEMPLATE.format(
        listener_spec=listener_spec,
        listener_note=listener_note,
        allow_anonymous=allow_anon,
        password_file_line=password_file_line,
        acl_file_line=acl_file_line,
    )


def generate_mosquitto_acl(profile: BrokerProfile) -> str:
    """Generate ACL file content for a private broker profile.

    Args:
        profile: BrokerProfile with private broker settings

    Returns:
        String content for mosquitto ACL file
    """
    return MOSQUITTO_ACL_TEMPLATE.format(
        username=profile.username or "meshanchor",
        region=profile.region,
        channel=profile.channel,
    )


# =============================================================================
# Profile Storage
# =============================================================================

PROFILES_FILENAME = "broker_profiles.json"


def _get_profiles_path() -> Path:
    """Get path to broker profiles config file."""
    return get_real_user_home() / ".config" / "meshanchor" / PROFILES_FILENAME


#: problem prefixes from _read_store — the TUI keys its advice on these
STORE_CORRUPT = "corrupt"
STORE_NO_ACCESS = "cannot open"


def _read_store(path: Path) -> Tuple[Optional[str], Dict[str, BrokerProfile], Dict[str, Any]]:
    """THE one reader of the profile store: (problem, parsed, unparsed).

    ``problem`` is None when the store is absent or readable, else why it is
    not ("not a profile store", a JSON/OS error). ``unparsed`` holds entries
    that do not load as a BrokerProfile (a value __post_init__ refuses, a
    newer version's field): never shown, so a save carries them through
    untouched. load, save and the default-creation all read through here
    (port review r2 L-1: two readers disagreed on what "unreadable" meant and
    load_profiles raised on shapes save refused).

    A minimal guard until MeshForge's F8 v2 store hardening is ported.
    """
    try:
        # path_present, NOT exists(): Python 3.14's exists() RETURNS False on
        # PermissionError (3.13 raised), so a blocked store read as absent
        # (problem None) — ported from MeshForge 2026-12-07
        if not path_present(path):
            return None, {}, {}
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        # cannot ACCESS is not corrupt: the file may be healthy (r3 L-5)
        return (f"{STORE_NO_ACCESS} ({type(e).__name__}: {e}) — check its "
                f"owner and permissions"), {}, {}
    except ValueError as e:                 # JSON + UnicodeDecodeError ⊂ ValueError
        return f"{STORE_CORRUPT} ({type(e).__name__}: {e})", {}, {}
    if not isinstance(data, dict) or not isinstance(data.get("profiles", {}), dict):
        return f"{STORE_CORRUPT} (not a profile store: wrong JSON shape)", {}, {}
    parsed, unparsed = {}, {}
    for name, entry in data.get("profiles", {}).items():
        try:
            parsed[name] = BrokerProfile(**entry)
        except TypeError as e:
            logger.warning("Skipping malformed profile '%s' (kept on disk): %s", name, e)
            unparsed[name] = entry
    return None, parsed, unparsed


def profile_store_problem() -> Optional[str]:
    """Why the profile store cannot be read (saves are refused), or None.
    Starts with STORE_CORRUPT (the content is bad — moving it aside is the
    fix) or STORE_NO_ACCESS (the file may be healthy — fix permissions)."""
    return _read_store(_get_profiles_path())[0]


def profile_store_unloaded() -> List[str]:
    """Names of profiles ON DISK that do not load (kept untouched by every
    save) — the TUI says so instead of showing an empty store (r3 L-4)."""
    return sorted(_read_store(_get_profiles_path())[2])


def move_unreadable_profile_store() -> Optional[Path]:
    """Move a CORRUPT store aside as ``<name>.unreadable.<n>`` (never
    deleted, mode 0600 — it may hold passwords) so setup can start fresh.
    Returns the backup path, or None when the store is readable, absent, only
    inaccessible (a permission problem: the file may be healthy, r3 L-5), or
    a symlink (the operator's own arrangement: never moved, r3 L-6)."""
    path = _get_profiles_path()
    problem = _read_store(path)[0]
    if problem is None or not problem.startswith(STORE_CORRUPT):
        return None
    if path.is_symlink():
        logger.warning("Broker profile store %s is a symlink — not moved", path)
        return None
    n = 1
    # path_present (lstat), NOT exists(): a dangling-symlink backup name is
    # TAKEN (exists() followed it → False → rename replaced it), and on 3.14
    # an EACCES read "free"; raising here = reset fails, nothing changed
    while path_present(backup := path.with_name(f"{path.name}.unreadable.{n}"),
                       follow_symlinks=False):
        n += 1
    os.rename(path, backup)
    try:
        os.chmod(backup, 0o600)
    except OSError as e:
        logger.warning("Could not tighten %s: %s", backup, e)
    logger.warning("Broker profile store moved aside: %s", backup)
    return backup


def load_profiles() -> Dict[str, BrokerProfile]:
    """Load broker profiles from config file.

    Returns:
        Dict mapping profile name to BrokerProfile. An unreadable store loads
        as {} (never raises) — but that {} is not "no profiles": saves refuse
        and profile_store_problem() says why.
    """
    problem, parsed, _ = _read_store(_get_profiles_path())
    if problem:
        logger.error("Broker profile store unreadable (%s) — saves refused", problem)
    return parsed


def _store_entry(p: BrokerProfile) -> Dict[str, Any]:
    """One profile as stored. ``lan_listener`` is written only when ON: code
    from before SEC-3/B refuses an unknown field (TypeError -> the profile is
    skipped, and its next save or default-creation wiped the store — SEC-3/B
    port review r1 #2), so a rollback keeps every loopback profile readable."""
    d = asdict(p)
    if not p.lan_listener:
        d.pop("lan_listener", None)
    return d


def save_profiles(profiles: Dict[str, BrokerProfile]) -> bool:
    """Save broker profiles to config file.

    Args:
        profiles: Dict mapping profile name to BrokerProfile

    Returns:
        True if saved successfully
    """
    profiles_path = _get_profiles_path()
    problem, _, unparsed = _read_store(profiles_path)
    if problem:
        # a save over a failed read would destroy every profile on disk
        logger.error("Refusing to save broker profiles over an unreadable "
                     "store (%s): %s", problem, profiles_path)
        return False
    any_active = any(p.is_active for p in profiles.values())
    carried = {}
    for name, entry in unparsed.items():
        if name in profiles:
            continue                      # the operator replaced it by name
        if any_active and isinstance(entry, dict) and entry.get("is_active"):
            entry = {**entry, "is_active": False}
        carried[name] = entry
    try:
        profiles_path.parent.mkdir(parents=True, exist_ok=True)

        data = {
            "profiles": {**{name: _store_entry(p) for name, p in profiles.items()},
                         **carried},
            "active_profile": next(
                (name for name, p in profiles.items() if p.is_active), None
            ),
        }

        # Atomic write via temp file
        tmp_path = profiles_path.with_suffix('.tmp')
        with open(tmp_path, 'w') as f:
            json.dump(data, f, indent=2)
        tmp_path.rename(profiles_path)

        return True
    except OSError as e:
        logger.error("Error saving broker profiles: %s", e)
        return False


def get_active_profile(profiles: Optional[Dict[str, BrokerProfile]] = None) -> Optional[BrokerProfile]:
    """Get the currently active broker profile.

    Args:
        profiles: Profiles dict (loaded if None)

    Returns:
        Active BrokerProfile or None
    """
    if profiles is None:
        profiles = load_profiles()

    for profile in profiles.values():
        if profile.is_active:
            return profile
    return None


def set_active_profile(name: str, profiles: Optional[Dict[str, BrokerProfile]] = None) -> bool:
    """Set a profile as the active broker profile.

    Args:
        name: Profile name to activate
        profiles: Profiles dict (loaded if None)

    Returns:
        True if activated successfully
    """
    if profiles is None:
        profiles = load_profiles()

    if name not in profiles:
        logger.error("Profile '%s' not found", name)
        return False

    # Stage the flags on COPIES; the caller's objects (what the screen
    # renders) change only after the save succeeded (port review r3 L-2:
    # a failed save left "Active: Yes" on screen, and a later save from that
    # screen would have persisted it)
    staged = {pname: replace(p, is_active=(pname == name))
              for pname, p in profiles.items()}
    if not save_profiles(staged):
        return False
    for pname, profile in profiles.items():
        profile.is_active = (pname == name)
    return True


# =============================================================================
# Mosquitto Service Management
# =============================================================================

# The user mosquitto drops to (its package creates it; the config may name
# another with `user`, which the generated config never does).
MOSQUITTO_RUN_USER = "mosquitto"


def install_mosquitto_config(profile: BrokerProfile) -> Tuple[bool, str]:
    """Install mosquitto configuration files for a private broker.

    Creates:
    - /etc/mosquitto/conf.d/meshanchor.conf
    - /etc/mosquitto/meshanchor_passwd (password file)
    - /etc/mosquitto/meshanchor_acl (ACL file)

    Requires root privileges.

    Args:
        profile: Private broker profile

    Returns:
        (success, message) tuple
    """
    if os.geteuid() != 0:
        return False, "Root privileges required. Run with sudo."

    refusal = listener_refusal(profile)
    if refusal:                       # before any file is touched
        return False, refusal

    conf_dir = MESHANCHOR_CONF_PATH.parent
    if not conf_dir.parent.exists():
        return False, (
            "Mosquitto not installed.\n"
            "Install with: sudo apt install mosquitto mosquitto-clients"
        )

    clash = sibling_listeners(profile.port, conf_dir)
    if clash:
        named = "\n".join(f"  {path}: {line}" for path, line in clash)
        return False, (
            f"Refused: another mosquitto config already uses port "
            f"{profile.port}:\n{named}\n\nTwo listeners on one port stop "
            f"mosquitto with 'Address already in use'. Nothing installed.\n"
            f"If that file is scripts/deploy_noc.sh's 01-meshanchor.conf (a "
            f"loopback, anonymous broker), delete it, then install again — "
            f"deploy_noc.sh will not put it back while meshanchor.conf "
            f"exists. Otherwise remove that listener first.")

    # mosquitto 2.0 drops root to its run user as soon as mosquitto.conf is
    # read, THEN opens password_file/acl_file; an unreadable one is fatal
    # (measured 2.0.21: rc 13, MeshForge 5e9567f0). Resolve that user BEFORE
    # any write — and only when this install writes one of those files
    # (anonymous writes none).
    writes_passwd = bool(not profile.allow_anonymous
                         and profile.username and profile.password)
    writes_acl = bool(profile.acl_enabled and not profile.allow_anonymous)
    broker = None
    if writes_passwd or writes_acl:
        try:
            broker = pwd.getpwnam(MOSQUITTO_RUN_USER)
        except KeyError:
            return False, (
                f"No '{MOSQUITTO_RUN_USER}' system user — the broker could "
                f"not read its password/ACL files. Nothing installed. "
                f"Reinstall the package: sudo apt install --reinstall mosquitto"
            )

    def _hand_to_broker(path: Path) -> None:
        # the broker's own user, owner-only: it carries the account, and
        # 2.0.x warns (future: refuses) on any other owner/group or mode
        os.chown(str(path), broker.pw_uid, broker.pw_gid)
        os.chmod(str(path), 0o600)

    passwd_written = False
    acl_written = False
    try:
        # Ensure conf.d exists
        conf_dir.mkdir(parents=True, exist_ok=True)

        # Password file FIRST, listener config LAST — a failed
        # mosquitto_passwd is the install's failure and no listener config
        # is written after it. (A hand-edited non-anonymous profile with a
        # blank password still gets a password_file line it never had a
        # file for — the TUI always generates a password; MF r3 #6.)
        messages = []
        if writes_passwd:
            passwd_path = Path("/etc/mosquitto/meshanchor_passwd")

            # `-c` ALWAYS — measured 2026-12-04 (2.0.21): `-b` alone fails
            # rc 1 on a missing file (no first install could succeed) and
            # APPENDS on an existing one (an old username kept
            # authenticating). `-c -b` writes exactly this profile's account.
            result = subprocess.run(
                ["mosquitto_passwd", "-c", "-b", str(passwd_path),
                 profile.username, profile.password],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                # its usage/error text can echo its argv
                err = result.stderr.strip().replace(profile.password, "***")
                return False, f"mosquitto_passwd failed — nothing installed: {err}"
            passwd_written = True
            _hand_to_broker(passwd_path)
            # `-c` rewrote the file: say so (review r1 #6 — the example
            # tells operators to add gateway users to this same file)
            messages.append(
                f"Password file written: {passwd_path} — it now holds ONLY "
                f"'{profile.username}'; any user added to it by hand was "
                f"removed (re-add with: sudo mosquitto_passwd {passwd_path} <user>)")

        # Write ACL file if enabled
        if writes_acl:
            acl_path = Path("/etc/mosquitto/meshanchor_acl")
            acl_content = generate_mosquitto_acl(profile)
            atomic_write_text(acl_path, acl_content)
            acl_written = True
            _hand_to_broker(acl_path)
            messages.append(f"ACL file written to {acl_path}")

        conf_path = MESHANCHOR_CONF_PATH
        conf_content = generate_mosquitto_conf(profile)
        # Atomic: a torn mosquitto.conf can stop the broker from starting.
        atomic_write_text(conf_path, conf_content)
        # No secret in it (password_file is a path) — world-readable so a
        # viewer-mode TUI can SAY what is installed (installed_listener)
        os.chmod(str(conf_path), 0o644)
        messages.insert(0, f"Config written to {conf_path}")

        return True, "\n".join(messages)

    except subprocess.TimeoutExpired:
        return False, "mosquitto_passwd timed out"
    except OSError as e:
        # say what this run already changed
        changed = []
        if passwd_written:
            changed.append("the password file was already updated (this "
                           "profile's account only)")
        if acl_written:
            changed.append("the ACL file was already replaced")
        done = (f" {'; '.join(changed).capitalize()}; the listener config "
                f"was not written. A changed file may still be root-only — "
                f"re-run Install Mosquitto Config before restarting "
                f"mosquitto, or it will not start." if changed else "")
        return False, f"File operation failed: {e}.{done}"


def check_mosquitto_installed() -> Tuple[bool, str]:
    """Check if mosquitto is installed and available.

    Returns:
        (installed, message) tuple
    """
    import shutil

    mosquitto_bin = shutil.which("mosquitto")
    mosquitto_passwd = shutil.which("mosquitto_passwd")

    if not mosquitto_bin:
        return False, (
            "Mosquitto broker not installed.\n\n"
            "Install with:\n"
            "  sudo apt install mosquitto mosquitto-clients"
        )

    if not mosquitto_passwd:
        return False, (
            "Mosquitto tools not fully installed.\n\n"
            "Install mosquitto-clients:\n"
            "  sudo apt install mosquitto-clients"
        )

    return True, "Mosquitto is installed"


def check_mosquitto_running() -> Tuple[bool, str]:
    """Check if mosquitto service is running.

    Returns:
        (running, message) tuple
    """
    status = _check_service('mosquitto')
    return status.available, status.message


def restart_mosquitto() -> Tuple[bool, str]:
    """Restart the mosquitto service after config changes.

    Returns:
        (success, message) tuple
    """
    if os.geteuid() != 0:
        return False, "Root privileges required. Run with sudo."

    return _apply_config_and_restart('mosquitto')


def enable_mosquitto_at_boot() -> Tuple[bool, str]:
    """Enable mosquitto to start at boot.

    Returns:
        (success, message) tuple
    """
    if os.geteuid() != 0:
        return False, "Root privileges required. Run with sudo."

    return _enable_service('mosquitto', start=True)


LOOPBACK_NAMES = ("localhost", "localhost.", "ip6-localhost", "ip6-loopback")


def is_loopback_host(host: str) -> bool:
    """THE loopback rule for broker hosts and listener addresses (profile
    reconnect, S2 ask, installed_listener): a loopback NAME, or an address
    that IS loopback (127.0.0.0/8, ::1 in any spelling) — never a prefix
    match ("127.example.com" is a hostname)."""
    h = (host or "").strip().lower()
    if h in LOOPBACK_NAMES:
        return True
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def host_needs_lan_ip(profile: BrokerProfile) -> bool:
    """True when the broker host is local — a WiFi radio on another node
    cannot reach 'localhost', so it must use this host's LAN IP (and the
    broker needs its LAN listener on — SEC-3/B). The command block shows a
    placeholder for it."""
    return is_loopback_host(profile.host)


def get_meshtastic_mqtt_setup_commands(profile: BrokerProfile) -> str:
    """Generate meshtastic CLI commands to configure the radio for this broker.

    Returns a multi-line string of commands the user can run.
    """
    lines = [
        "# Configure Meshtastic radio MQTT module for this broker",
        f"# Profile: {profile.name}",
        "",
    ]

    host = profile.host
    if host_needs_lan_ip(profile):
        lines.append("# NOTE: Set broker to your device's LAN IP, not localhost")
        lines.append("# The radio needs the IP of the machine running mosquitto")
        host = "<YOUR_SERVER_IP>"

    cmd_parts = ["meshtastic", "--host", "localhost"]
    cmd_parts.extend(["--set", "mqtt.enabled", "true"])
    cmd_parts.extend(["--set", "mqtt.address", host])

    if profile.username:
        cmd_parts.extend(["--set", "mqtt.username", profile.username])
    if profile.password:
        cmd_parts.extend(["--set", "mqtt.password", profile.password])

    cmd_parts.extend(["--set", "mqtt.encryption_enabled", "true"])
    cmd_parts.extend(["--set", "mqtt.json_enabled", str(profile.json_enabled).lower()])
    cmd_parts.extend(["--set", "mqtt.tls_enabled", str(profile.use_tls).lower()])

    lines.append(" \\\n  ".join(cmd_parts))
    lines.append("")

    # Channel uplink/downlink
    lines.append("# Enable uplink (mesh -> MQTT) and downlink (MQTT -> mesh)")
    lines.append("meshtastic --host localhost \\")
    lines.append("  --ch-set uplink_enabled true --ch-index 0 \\")
    lines.append("  --ch-set downlink_enabled true --ch-index 0")

    return "\n".join(lines)


# =============================================================================
# Convenience: Initialize default profiles
# =============================================================================

def ensure_default_profiles() -> Dict[str, BrokerProfile]:
    """Ensure default broker profiles exist. Creates them if missing.

    Returns:
        Dict of all profiles (existing + newly created defaults)
    """
    problem, profiles, unparsed = _read_store(_get_profiles_path())

    # Create defaults only when the store is truly empty: an unreadable store,
    # or one whose every entry was skipped, is not "no profiles" — writing
    # defaults over it destroyed them (SEC-3/B port review r1 #3). The TUI
    # says so and offers to move an unreadable store aside (r2 M-1).
    if not profiles and (problem or unparsed):
        logger.error("Broker profile store unreadable or holds only entries "
                     "that do not load — defaults NOT written: %s",
                     _get_profiles_path())
        return profiles
    if not profiles:
        profiles["meshanchor_private"] = create_private_profile()
        profiles["meshtastic_public"] = create_public_profile()
        if not save_profiles(profiles):
            # never hand back profiles the store does not hold — each call
            # would mint a new private password nobody can use (r3 L-3)
            logger.error("Default broker profiles NOT saved (%s)", _get_profiles_path())
            return {}
        logger.info("Created default broker profiles")

    return profiles
