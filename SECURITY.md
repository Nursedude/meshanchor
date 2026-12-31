# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.4.x (current `main`) | :white_check_mark: |
| older   | :x:                |

MeshAnchor is beta software run from `main`; fixes land on `main`, not on old tags.

## Reporting a Vulnerability

**Please do NOT report security vulnerabilities through public GitHub issues.**

Instead, use GitHub's private form: this repository's **Security** tab, then
**Report a vulnerability**. Only the maintainer sees it. If you cannot use the
form, open a GitHub issue titled **"Security contact request"** with no details
of the problem, and the maintainer will reply with a private channel.

This is a one-maintainer project: we aim to answer within a few days, and a
confirmed issue is fixed on `main` as soon as complexity allows.

In the form or the private channel, and only there, please include:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

## Security Measures

MeshAnchor implements the following security measures:

### Coding Standards (Linter-Enforced)

MeshAnchor's custom linter (`scripts/lint.py`) enforces ten security rules (MF001-MF010):

| Rule | Description | Severity |
|------|-------------|----------|
| **MF001** | No `Path.home()` — use `get_real_user_home()` for sudo compatibility | Error |
| **MF002** | No `shell=True` in subprocess calls — use argument lists | Error |
| **MF003** | No bare `except:` — always specify exception type | Warning |
| **MF004** | All `subprocess.run()`/`call()` must include `timeout` | Warning |
| **MF005** | *(Removed)* — was GTK4 thread dispatch (GTK4 removed in v0.5.x) | Retired |
| **MF006** | No `safe_import()` for first-party modules — use direct imports | Error |
| **MF007** | No direct `TCPInterface()` — use connection manager or acquire lock | Error |
| **MF008** | No raw `systemctl` for service state — use `service_check` helpers | Warning |
| **MF009** | `RNS.Reticulum()` must include `configdir=` parameter | Error |
| **MF010** | No `time.sleep()` in daemon loops — use `_stop_event.wait()` | Warning |

### Command Injection Prevention

- No `os.system()` calls — all commands use `subprocess.run()` with argument lists
- No `shell=True` in subprocess calls
- `shlex.split()` for parsing user-provided commands where needed
- All subprocess calls include timeout parameters

### Input Validation

All user input is validated before use:

- **Message content**: 230-byte limit, UTF-8 validation
- **Node IDs**: Hexadecimal format validation (8-16 characters)
- **File paths**: Path traversal prevention
- **YAML parsing**: All uses of `yaml.safe_load()` (no unsafe `yaml.load()`)
- **Journalctl time parameters**: Whitelist validation with safe patterns only

### Privilege Separation

- **Viewer Mode** (default, no sudo): Monitoring, RF calculations, API data
- **Admin Mode** (sudo): Service control, `/etc/` configuration, hardware
- `get_real_user_home()` ensures config files target the real user's home under sudo
- Service operations use `utils/service_check.py` as single source of truth

### Network Security

- MeshAnchor's own services listen on `127.0.0.1`, **except the map**, which listens on every interface (see **Known gaps**)
- The daemon's API (`127.0.0.1:8081`) answers only root and the account that runs it, and never a web page (`src/utils/local_api_gate.py`)
- HTTPS for external API calls (NOAA SWPC, GitHub)
- Local services (Prometheus, HamClock) use HTTP on localhost only
- SSL certificate verification enabled by default in agent protocol

### Secure Defaults

- Services listen on localhost, except the map (see **Known gaps**); the map, the daemon and the fleet collector and watchdog run as you, not as root
- Sensitive operations require confirmation via TUI dialogs
- No secrets stored in code or committed config files

### Known gaps (installed defaults)

**On your box: System > Security Check** shows which running services are root, which ones the network can reach, and who can log in to the MQTT broker. Open the app in Admin mode, or ports it cannot see read UNKNOWN.

Where an installed box can be weaker than the list above says. Each row names
how to check and fix it on your box.

| Gap | Where | What it means / the fix |
|-----|-------|-------------------------|
| The map listens on **every interface**, and part of it answers **without a login** | `scripts/meshanchor-map.service` (`--host 0.0.0.0`) and the code's own default | Anyone who can reach the port can read the map, the node list, the `/fleet` pages and the delivery records (message ids and states, no message text). Opening the map can start a node collection that uses the radio, at most once in 30 seconds. Message text (`/api/messages/received`, `/api/messages/queue`) and the radio's own pages (`/api/radio/*`) answer only this box, its own LAN and the networks in `/etc/meshanchor/trusted_networks`; that is an address check, not a login. Sending on the radio and restarting it need a login, from this box itself. Run it on a LAN you trust, or change `--host` to `127.0.0.1` in the unit |
| On installs from **before 2026-12-25 the map, the daemon, the fleet collector and the fleet watchdog run as root** | `/etc/systemd/system/meshanchor-map.service`, `meshanchor-daemon.service`, `meshanchor-fleet-collector.service`, `meshanchor-fleet-watchdog.service` | A flaw in the map could reach the whole box. Check: `systemctl show -p Id -p LoadState -p User meshanchor-map meshanchor-daemon meshanchor-fleet-collector meshanchor-fleet-watchdog` (an empty `User=` or `root` means root; `LoadState=not-found` or `masked` means that one does not run here). `sudo bash scripts/update.sh` converts the ones you have, and puts them back if one does not start |
| The **orchestrator still runs as root** | `/etc/systemd/system/meshanchor.service` (`src/core/orchestrator.py`) | It starts, stops and restarts `rnsd` and `meshtasticd` and repairs their files under `/etc`. It opens no network port. Its code is in `/opt/meshanchor`, so whoever can write there can run code as root: keep that folder yours alone. If you do not need it, `sudo systemctl disable --now meshanchor` turns it off; that also stops `meshtasticd` (not `rnsd`), so start `meshtasticd` again yourself |
| The **passwordless sudo rule is the same as full root** for the account it names | `scripts/010_meshanchor.sudoers`, put in place by `sudo bash scripts/install_sudoers.sh` | It lets that account run `launcher.py` as root, a file the account can edit, and add settings to a system service. It names one account, `wh6gxz`; on a box without that account it gives nobody anything. Check: `sudo ls /etc/sudoers.d/010_meshanchor`. Remove it if that account should not be root: `sudo rm /etc/sudoers.d/010_meshanchor`; scheduled jobs that restart MeshAnchor then need a password |
| **`rnsd` runs as root where MeshAnchor wrote its service** | `/etc/systemd/system/rnsd.service` (`scripts/install_noc.sh`; `scripts/update.sh` before 2026-12-25) | It is the Reticulum daemon: it talks to the network and to an RNode radio. Check: `systemctl show -p User rnsd` (empty or `root`). The installer and updater do not change it; the RNS diagnostics in the TUI offer to run it as another user when the two do not match |
| **`meshtasticd` runs as root where an older MeshAnchor wrote its service** | `/etc/systemd/system/meshtasticd.service` from `scripts/install_noc.sh` or the in-app install before 2026-12-25, and an older `meshtasticd-alt.service` | It listens on the network (port 4403, and the web port if turned on), so a flaw in it could reach the whole box. New installs use the Debian package's own service, which runs as the `meshtasticd` user, or write one for that user (`src/utils/meshtasticd_setup.py`). An installer never changes the user of a service that exists: the node's identity and channels are under `/root`, and without them the radio comes back as a new node. For the same reason it still writes a root service, and says so, where the node is under `/root` but no service runs it. Check: System > Security Check, or `systemctl show -p User meshtasticd` (empty or `root`). System > Radio Off Root moves it to its own user with the data, proves it is the same node, and puts everything back if not (`src/utils/radio_account.py`); an older `meshtasticd-alt.service` it does not change. Until then, keep those ports on a network you trust |
| Radio udev rules on **older installs are world-writable** (`MODE="0666"`) | `/etc/udev/rules.d/99-meshtastic.rules` written by `scripts/install_noc.sh` before SEC-3/A, and `/etc/udev/rules.d/99-meshcore.rules` copied from `scripts/99-meshcore.rules` before SEC-3/A (`0666` with no group) | Any local user can talk to the radio. New installs that set up meshtasticd write `MODE="0660"` with a group (`dialout`, `spi`) and add the operator to `dialout`; a MeshCore-only install writes no rule and adds only the operator to `dialout`, so add any other user that opens the radio yourself (`sudo usermod -aG dialout <user>`, then log out and back in). The installer never rewrites an existing file, so an upgraded box keeps the old rule: check with `grep 0666 /etc/udev/rules.d/99-meshtastic.rules /etc/udev/rules.d/99-meshcore.rules`; confirm every user that opens a radio is in `dialout` (`id <user>`) and, for an SPI HAT, that group `spi` exists with the meshtasticd user in it (`getent group spi`); then fix 99-meshtastic with `sudo sed -i 's/MODE="0666"/MODE="0660"/' /etc/udev/rules.d/99-meshtastic.rules`, fix 99-meshcore in place (it may carry your radio's serial pin) with `sudo sed -i 's/MODE="0666"$/MODE="0660", GROUP="dialout"/' /etc/udev/rules.d/99-meshcore.rules`, and run `sudo udevadm control --reload-rules && sudo udevadm trigger`. Re-run the `grep 0666` check afterwards: a hand-edited line (trailing text after `MODE`) is not matched by the 99-meshcore sed and needs editing by hand |
| Generated Mosquitto config on **older installs listens on every interface**, and may not start | `/etc/mosquitto/conf.d/meshanchor.conf` written by `install_mosquitto_config` (`src/utils/broker_profiles.py`) before SEC-3/B (`bind_address 0.0.0.0` + an address-less `listener`) | New configs listen on loopback (`listener <port> localhost`) unless the profile's **LAN listener** is turned on in the Broker Manager, and a LAN listener without a username AND password is refused. An installed file is not rewritten until you run Install Mosquitto Config again: check with `grep -n -e '^listener' -e '^bind_address' -e '^persistence' /etc/mosquitto/conf.d/meshanchor.conf` (the profile menu's "Installed:" line reads the same file). Older files also set `persistence_location`, which the stock `/etc/mosquitto/mosquitto.conf` already sets, so mosquitto refuses to start (`Duplicate persistence_location`); and they left `/etc/mosquitto/meshanchor_passwd` / `meshanchor_acl` root-owned, which mosquitto 2.x cannot read after dropping root. Re-running Install Mosquitto Config fixes all three — but it rewrites the password file to hold ONLY the profile's user (re-add others with `sudo mosquitto_passwd /etc/mosquitto/meshanchor_passwd <user>`). By hand instead (loopback, the new default): `sudo sed -i -e '/^bind_address/d' -e '/^persistence/d' -e 's/^listener 1883$/listener 1883 localhost/' /etc/mosquitto/conf.d/meshanchor.conf` — the old `bind_address` line opens a SECOND listener on 1883 that collides with the first, so it must go too — then `sudo chown mosquitto:mosquitto /etc/mosquitto/meshanchor_passwd /etc/mosquitto/meshanchor_acl && sudo chmod 0600 /etc/mosquitto/meshanchor_passwd /etc/mosquitto/meshanchor_acl`. Either way, if another conf.d file already uses the port (`scripts/deploy_noc.sh` installs `01-meshanchor.conf` with `listener 1883 127.0.0.1`), mosquitto stops with "Address already in use": Install Mosquitto Config refuses and names that file; remove its listener first (`deploy_noc.sh` no longer drops `01-meshanchor.conf` once `meshanchor.conf` exists). That check reads the main `mosquitto.conf`, every `include_dir` file it names and `conf.d`; a file it cannot read is reported as UNKNOWN and the install is refused. Not covered: a `password_file`/`acl_file` set in another file still stops mosquitto after the restart — check `systemctl is-active mosquitto` and `journalctl -u mosquitto -n 20` after every restart. Install's port check covers its own port only, and another file that sets `allow_anonymous true` can let clients in although this config asks for a password. **Broker Manager > Mosquitto Service > Status** checks the running broker (which addresses it listens on, and whether a login without a password gets in) and names other listeners and such lines in the config files (at most 12, then a count). It does not work out which file wins; the login attempt answers that for the running broker. A broker that only accepts certain client ids can refuse that attempt and still let others in. By hand: list them with `sudo grep -RnE '^[[:space:]]*(listener|port|bind_address|allow_anonymous|per_listener_settings|include_dir)' /etc/mosquitto --include='*.conf'`; if an `include_dir` line names a folder outside `/etc/mosquitto`, run the same command on that folder too. What is really listening: `sudo ss -ltnp | grep mosquitto` |

### Unsafe Deserialization Prevention

- No `pickle.loads()` usage
- No `eval()` or `exec()` in production code
- All SQL uses parameterized queries with `?` placeholders

## Security Audit History

These audits are from before MeshAnchor split off from MeshForge (2026-04-01), so
they carry MeshForge's version numbers.

### v0.5.4-beta (2026-03-02) - Routine Security Review

Full codebase audit (285 Python files) using automated linter (`scripts/lint.py --all`), test suite, and manual analysis.

| Category | Result |
|----------|--------|
| Linter errors | 0 |
| Linter warnings | 7 (all MF010 — `time.sleep()` in daemon loops) |
| Tests passing | 2,459 of 2,474 (17 skipped) across 67 files |
| `shell=True` / `eval()` / `exec()` | None |
| Hardcoded secrets | None |
| SQL injection vectors | None (parameterized queries throughout) |
| `Path.home()` violations | None |
| Installation paths | All 6 deployment profiles verified |

**MF010 locations** (non-critical, graceful shutdown improvement):
- `src/launcher_tui/handlers/rns_diagnostics.py` (4 instances)
- `src/launcher_tui/handlers/rns_monitor.py` (1 instance)
- `src/utils/message_listener.py` (1 instance)
- `src/utils/telemetry_poller.py` (1 instance)

### v0.5.4-beta (2026-02-21) - Comprehensive Security Review

Full codebase audit (274 Python files, 153K lines) using automated linter, auto-review system, and manual grep analysis across all OWASP categories.

| Finding | Severity | Status |
|---------|----------|--------|
| stderr file handle not context-managed (`main.py`) | Low | Fixed |
| `webbrowser.open()` with f-string file paths | Low | Fixed |
| SECURITY.md version/feature drift | High (docs) | Fixed |

**Clean audit results:**
- 0 linter violations (MF001-MF006; MF007-MF010 not yet implemented at time of audit)
- No `shell=True`, `os.system()`, `eval()`, `exec()`, `pickle.loads()`
- No hardcoded secrets or API keys
- All YAML uses `safe_load`, all SQL uses parameterized queries
- SSL verification defaults to `True`

### v0.4.2 (2026-01-03) - Initial Security Audit

| Issue | Severity | Status |
|-------|----------|--------|
| Journalctl time parameter injection | Critical | Fixed |
| Insecure default binding (0.0.0.0) | High | Fixed |
| Missing security headers | High | Fixed |
| TUI command injection via split() | High | Fixed |
| Missing message validation | Medium | Fixed |

## Development Security Guidelines

When contributing to MeshAnchor, follow these security practices:

### Do

- Use `subprocess.run()` with argument lists and `timeout`
- Validate all user input before use
- Use `get_real_user_home()` from `utils/paths.py` instead of `Path.home()`
- Use `check_service()` from `utils/service_check.py` for service operations
- Use `yaml.safe_load()` for YAML parsing
- Use parameterized queries for SQL
- Bind to `127.0.0.1` by default

### Don't

- Use `os.system()` or `os.popen()`
- Use `shell=True` in subprocess
- Use `Path.home()` directly (breaks under sudo)
- Trust user input without validation
- Store secrets in code or config files
- Use `eval()`, `exec()`, or `pickle.loads()`
- Use `safe_import()` for first-party modules

### Code Examples

**Safe subprocess usage:**
```python
# Good
subprocess.run(["journalctl", "-u", "meshtasticd", "--since", validated_time], timeout=30)

# Bad - never do this
os.system(f"journalctl --since {user_input}")
subprocess.run(f"journalctl --since {user_input}", shell=True)
```

**Safe path handling under sudo:**
```python
# Good - works correctly with sudo
from utils.paths import get_real_user_home
config = get_real_user_home() / ".config" / "meshanchor" / "settings.json"

# Bad - returns /root when running with sudo
config = Path.home() / ".config" / "meshanchor" / "settings.json"
```

**Input validation:**
```python
# Good
def validate_node_id(node_id):
    if not node_id:
        return False
    if not re.match(r'^[a-fA-F0-9]{8,16}$', node_id):
        return False
    return True

# Bad - trusting user input
node_id = request.form.get('node_id')
send_message(node_id, message)  # No validation!
```

## Security Contact

Use **Report a vulnerability** on the Security tab. The backup is a GitHub issue titled "Security contact request" with no details; the maintainer will reply with a private channel.

## Acknowledgments

Thanks to security researchers and contributors who help keep MeshAnchor secure.

---
*Made with aloha for the mesh community*
