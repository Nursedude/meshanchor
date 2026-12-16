"""MeshChatX systemd-user service control + state SSOT.

Ported from MeshForge for Phase 8.2. Structural deltas vs the
meshcore-chat tmux pane (the sister handler in this batch):

* No tmux. MeshChatX is a long-lived HTTP server, so the analog of
  "is the wrapped process actually up?" is a port-bind check on
  127.0.0.1:8000 against the unit's MainPID.
* No "attach" action. The operator opens a browser at
  ``http://127.0.0.1:8000/`` (or via SSH tunnel) instead of
  attaching a terminal.
* Refuse-loud guard is the wrapper's exit-87 path on rpc_key
  mismatch, surfaced via ``StartLimitBurst=5`` exactly as the
  meshcore-chat unit does for chat API unreachable.

Privilege model: the TUI may run under sudo (root) or as a normal
user. ``systemctl --user`` only addresses the invoking user's
manager, so when SUDO_USER is set we exec systemctl through ``sudo
-u <user> -H env XDG_RUNTIME_DIR=... DBUS_SESSION_BUS_ADDRESS=...
systemctl --user``.
"""

import ipaddress
import logging
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from utils.paths import get_real_user_home, get_real_username

logger = logging.getLogger(__name__)

_UNIT_TEMPLATE = (
    Path(__file__).resolve().parents[3]
    / "templates" / "systemd" / "meshchatx-user.service"
)
_WRAPPER_TEMPLATE = (
    Path(__file__).resolve().parents[3]
    / "templates" / "python" / "meshchatx_wrapper.sh"
)
_INSTALLER = (
    Path(__file__).resolve().parents[3]
    / "scripts" / "install_meshchatx.sh"
)
_UNIT_FILENAME = "meshchatx.service"
_WRAPPER_FILENAME = "meshchatx_wrapper.sh"
_DEFAULT_PORT = 8000
_DEFAULT_HOST = "127.0.0.1"


def _listen_host(addr: str) -> str:
    """``0.0.0.0:8000`` -> ``0.0.0.0``; ``[::1]:8000`` -> ``::1``; ``*:8000`` -> ``*``."""
    return addr.rsplit(":", 1)[0].strip("[]")


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def lan_open(addrs: List[str]) -> bool:
    """True when any LISTEN address is reachable from beyond this box."""
    return any(not _is_loopback(_listen_host(a)) for a in addrs)


def local_url(addrs: List[str], port: int) -> str:
    """The URL that reaches the web UI from THIS box, given the real binds.

    A wildcard (``0.0.0.0`` / ``*``) or 127.0.0.1 bind answers on
    127.0.0.1; ``::`` / ``::1`` on ``[::1]``; anything else only on its own
    address. No listener -> the default, for the "not bound" screens.
    """
    hosts = [_listen_host(a) for a in addrs]
    if not hosts or any(h in ("0.0.0.0", "*", _DEFAULT_HOST) for h in hosts):
        return f"http://{_DEFAULT_HOST}:{port}/"
    if any(h in ("::", "::1") for h in hosts):
        return f"http://[::1]:{port}/"
    h = hosts[0]
    return f"http://[{h}]:{port}/" if ":" in h else f"http://{h}:{port}/"


class MeshChatXServiceOpsMixin:
    """Service-state + control for the MeshChatX user daemon."""

    # ------------------------------------------------------------------
    # Low-level: user-scope systemctl invocation
    # ------------------------------------------------------------------

    def _user_systemctl_argv(self, verbs: List[str]) -> List[str]:
        sudo_user = os.environ.get('SUDO_USER')
        if not sudo_user or sudo_user == 'root':
            return ['systemctl', '--user'] + verbs
        try:
            uid = pwd.getpwnam(sudo_user).pw_uid
        except KeyError:
            logger.warning(
                "SUDO_USER=%s not found in passwd; falling back to "
                "plain systemctl --user", sudo_user,
            )
            return ['systemctl', '--user'] + verbs
        runtime_dir = f"/run/user/{uid}"
        dbus = f"unix:path={runtime_dir}/bus"
        return [
            'sudo', '-u', sudo_user, '-H', 'env',
            f'XDG_RUNTIME_DIR={runtime_dir}',
            f'DBUS_SESSION_BUS_ADDRESS={dbus}',
            'systemctl', '--user',
        ] + verbs

    _MANAGER_VERBS = frozenset({"daemon-reload", "daemon-reexec"})

    def _systemctl_user(
        self, verb: str, timeout: int = 15,
    ) -> Tuple[bool, str]:
        verbs = [verb] if verb in self._MANAGER_VERBS else [verb, 'meshchatx']
        argv = self._user_systemctl_argv(verbs)
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            return proc.returncode == 0, out.strip()
        except subprocess.TimeoutExpired:
            return False, f"systemctl --user {verb} timed out"
        except FileNotFoundError:
            return False, "systemctl not found — not a systemd system?"
        except (subprocess.SubprocessError, OSError) as e:
            return False, f"systemctl --user {verb} failed: {e}"

    def _user_systemctl_text(
        self, verbs: List[str], timeout: int = 10,
    ) -> Tuple[int, str]:
        argv = self._user_systemctl_argv(verbs)
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout,
            )
            return proc.returncode, (proc.stdout or "").strip()
        except (subprocess.TimeoutExpired, subprocess.SubprocessError,
                FileNotFoundError, OSError) as e:
            logger.debug("systemctl --user %s failed: %s", verbs, e)
            return -1, ""

    # ------------------------------------------------------------------
    # Liveness probe: is the HTTP port bound by the unit's MainPID?
    # ------------------------------------------------------------------

    def _listen_addrs(self, pid: int, port: int = _DEFAULT_PORT) -> List[str]:
        """Local addresses of the LISTEN sockets on ``port`` held by ``pid``.

        We check ``ss -tnlp`` rather than a generic port scan so we can
        attribute the bind to the meshchatx process and not, e.g., an
        unrelated dev server. Falls back to every listener on the port when
        no line names ``pid`` (the MainPID may be a parent whose child
        holds the socket, or the ``users:`` field may be unpopulated).
        The address is what the TUI shows: measured, never re-derived from
        meshchatx.env.
        """
        if pid <= 0:
            return []
        ss_bin = shutil.which("ss")
        if not ss_bin:
            return []
        try:
            proc = subprocess.run(
                [ss_bin, '-Htnlp', f'sport = :{port}'],
                capture_output=True, text=True, timeout=5,
            )
        except (subprocess.SubprocessError, OSError):
            return []
        if proc.returncode != 0:
            return []
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        # ss output: "users:(("meshchatx",pid=12345,fd=8))"
        mine = [ln for ln in lines if re.search(rf"pid={pid}\b", ln)]
        return [ln.split()[3] for ln in (mine or lines) if len(ln.split()) >= 4]

    def _port_bound_by_pid(self, pid: int, port: int = _DEFAULT_PORT) -> bool:
        """Return True if ``pid`` (or a child) holds a LISTEN on ``port``."""
        return bool(self._listen_addrs(pid, port))

    # ------------------------------------------------------------------
    # State SSOT
    # ------------------------------------------------------------------

    def _meshchatx_service_state(self) -> dict:
        """Return the authoritative state of the MeshChatX user unit.

        Keys:
            unit_installed    — bool: ~/.config/systemd/user/meshchatx.service exists
            wrapper_installed — bool: ~/.config/meshanchor/meshchatx_wrapper.sh exists
            active            — bool: systemctl --user is-active
            enabled           — bool: systemctl --user is-enabled
            sub_state         — str:  "running" / "exited" / "failed" / ...
            main_pid          — int:  MainPID
            n_restarts        — int:  NRestarts
            port_bound        — bool: a :8000 LISTEN attributable to the unit
            listen            — List[str]: that LISTEN's local addresses (ss)
            port              — int:  the port we expect (default 8000)
            error             — Optional[str]: transient reason state is UNKNOWN
        """
        unit_path = (
            get_real_user_home() / ".config" / "systemd" / "user"
            / _UNIT_FILENAME
        )
        wrapper_path = (
            get_real_user_home() / ".config" / "meshanchor" / _WRAPPER_FILENAME
        )
        state = {
            "unit_installed": unit_path.exists(),
            "wrapper_installed": wrapper_path.exists(),
            "active": False,
            "enabled": False,
            "sub_state": "",
            "main_pid": 0,
            "n_restarts": 0,
            "port_bound": False,
            "listen": [],
            "port": _DEFAULT_PORT,
            "error": None,
        }

        rc, out = self._user_systemctl_text(['is-active', 'meshchatx'])
        if rc == 0 and out == "active":
            state["active"] = True
        elif rc == -1:
            state["error"] = "systemctl --user unreachable"
            return state

        rc, out = self._user_systemctl_text(['is-enabled', 'meshchatx'])
        if rc == 0 and out in ("enabled", "enabled-runtime", "static",
                               "alias"):
            state["enabled"] = True

        rc, out = self._user_systemctl_text([
            'show', 'meshchatx',
            '-p', 'SubState', '-p', 'MainPID', '-p', 'NRestarts',
        ])
        if rc == 0:
            for line in out.splitlines():
                if '=' not in line:
                    continue
                k, v = line.split('=', 1)
                v = v.strip()
                if k == "SubState":
                    state["sub_state"] = v
                elif k == "MainPID":
                    try:
                        state["main_pid"] = int(v)
                    except ValueError:
                        pass
                elif k == "NRestarts":
                    try:
                        state["n_restarts"] = int(v)
                    except ValueError:
                        pass

        state["listen"] = self._listen_addrs(state["main_pid"], state["port"])
        state["port_bound"] = bool(state["listen"])
        return state

    def _service_state_line(self, state: Optional[dict] = None) -> str:
        """One-line summary for menu subtitles."""
        s = state if state is not None else self._meshchatx_service_state()
        if not s["unit_installed"]:
            return "Service: not installed"
        if s["error"]:
            return f"Service: unknown ({s['error']})"
        if s["active"]:
            parts = [f"active ({s['sub_state'] or 'running'})"]
            if s["main_pid"]:
                parts.append(f"PID {s['main_pid']}")
            if s["port_bound"]:
                parts.append(f":{s['port']} bound")
                if lan_open(s.get("listen") or []):
                    parts.append("LAN-open")
            else:
                parts.append(f":{s['port']} NOT bound")
            if s["n_restarts"] > 0:
                parts.append(f"{s['n_restarts']} restarts")
            return "Service: " + ", ".join(parts)
        if s["sub_state"] == "failed":
            return "Service: failed (see journal)"
        word = "inactive"
        if s["enabled"]:
            word += ", enabled"
        return f"Service: {word}"

    def _print_service_state_block(self) -> None:
        """Print the --- Service State --- block of the status screen."""
        svc = self._meshchatx_service_state()
        if not svc["unit_installed"]:
            print("  Unit:      NOT INSTALLED "
                  "(~/.config/systemd/user/meshchatx.service)")
            print("  Install:   sudo bash "
                  "/opt/meshanchor/scripts/install_meshchatx.sh")
            return
        active_word = "ACTIVE" if svc["active"] else "inactive"
        enabled_word = "enabled" if svc["enabled"] else "disabled"
        line = f"  Unit:      {active_word} / {enabled_word}"
        if svc["sub_state"]:
            line += f" ({svc['sub_state']})"
        print(line)
        if svc["main_pid"]:
            print(f"  MainPID:   {svc['main_pid']}")
        if svc["active"]:
            if svc["port_bound"]:
                listen = svc.get("listen") or []
                print(f"  Port:      {svc['port']} bound (web UI up)")
                if listen:
                    note = ("  \033[0;33mLAN-open, plain HTTP\033[0m"
                            if lan_open(listen) else "  (this box only)")
                    print(f"  Listen:    {', '.join(listen)}{note}")
                print(f"  Open:      {local_url(listen, svc['port'])}")
            else:
                print(f"  Port:      \033[0;33m{svc['port']} NOT bound — "
                      f"daemon may still be warming up\033[0m")
        if svc["n_restarts"] and svc["n_restarts"] > 0:
            print(f"  Restarts:  \033[0;33m{svc['n_restarts']} — check "
                  f"journalctl --user-unit=meshchatx\033[0m")
            logger.warning(
                "MeshChatX user unit has restarted %d times",
                svc["n_restarts"],
            )
        if svc["error"]:
            print(f"  Note:      {svc['error']}")

    # ------------------------------------------------------------------
    # Operator actions
    # ------------------------------------------------------------------

    def _service_control_menu(self):
        while True:
            state = self._meshchatx_service_state()
            subtitle = self._service_state_line(state)

            choices: List[Tuple[str, str]] = []
            if not state["unit_installed"]:
                choices.append(("install", "Install MeshChatX (canonical installer)"))
            else:
                if state["active"]:
                    choices.append(("restart", "Restart service"))
                    choices.append(("stop", "Stop service"))
                else:
                    choices.append(("start", "Start service"))
                if state["enabled"]:
                    choices.append(("disable", "Disable at login (keeps running)"))
                else:
                    choices.append(("enable", "Enable at login"))
                choices.append(("linger", "Enable linger (survives logout)"))
                choices.append(("reinstall_canonical",
                               "Reinstall (canonical, idempotent)"))
            choices.append(("back", "Back"))

            choice = self.ctx.dialog.menu(
                "MeshChatX Service Control",
                subtitle,
                choices,
            )
            if choice is None or choice == "back":
                return

            dispatch = {
                "install": ("Install MeshChatX",
                            self._run_canonical_installer),
                "reinstall_canonical": ("Reinstall MeshChatX",
                                        self._run_canonical_installer),
                "start": ("Start service",
                          lambda: self._run_systemctl_and_report("start")),
                "stop": ("Stop service",
                         lambda: self._run_systemctl_and_report("stop")),
                "restart": ("Restart service",
                            lambda: self._run_systemctl_and_report("restart")),
                "enable": ("Enable service",
                           lambda: self._run_systemctl_and_report("enable")),
                "disable": ("Disable service",
                            lambda: self._run_systemctl_and_report("disable")),
                "linger": ("Enable linger", self._enable_linger),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "MeshChatXServiceOpsMixin._service_control_menu")

    def _run_systemctl_and_report(self, verb: str) -> None:
        ok, out = self._systemctl_user(verb)
        title = f"{verb.capitalize()}: " + ("OK" if ok else "FAILED")
        body = out if out else (
            f"systemctl --user {verb} meshchatx completed."
        )
        if verb in ("start", "stop", "restart"):
            _, active = self._user_systemctl_text(['is-active', 'meshchatx'])
            body += f"\n\nis-active: {active or '(empty)'}"
        self.ctx.dialog.msgbox(title, body)

    def _run_canonical_installer(self) -> None:
        """Shell out to ``scripts/install_meshchatx.sh`` (idempotent)."""
        if not _INSTALLER.is_file():
            self.ctx.dialog.msgbox(
                "Installer missing",
                f"{_INSTALLER} not found. Update MeshAnchor and try again.",
            )
            return
        if not self.ctx.dialog.yesno(
            "Run MeshChatX canonical installer?",
            f"Run:\n\n  bash {_INSTALLER}\n\n"
            "This refreshes the pipx install (downloads the latest\n"
            "wheel from gitea), the wrapper, and the systemd user\n"
            "unit. Identity at ~/.local/share/meshchatx/ is preserved.\n\n"
            "Idempotent — safe to re-run on an already-aligned box.\n\n"
            "Proceed?",
        ):
            return

        proc = subprocess.run(
            ['bash', str(_INSTALLER)],
            capture_output=True, text=True, timeout=600,
        )
        out = (proc.stdout or '') + (
            f"\n[stderr]\n{proc.stderr}" if proc.stderr else ''
        )
        title = (
            "MeshChatX install: OK"
            if proc.returncode == 0
            else f"MeshChatX install returned {proc.returncode}"
        )
        body_out = out[-2400:] if len(out) > 2400 else out
        self.ctx.dialog.msgbox(title, body_out or "(no output)")

    def _enable_linger(self) -> None:
        sudo_user = os.environ.get('SUDO_USER') or get_real_username()
        if not sudo_user or sudo_user == 'root':
            self.ctx.dialog.msgbox(
                "Linger not applicable",
                "Linger is only meaningful for non-root users.\n"
                "Run MeshAnchor via 'sudo' from your normal account.",
            )
            return
        argv = (
            ['loginctl', 'enable-linger', sudo_user]
            if os.geteuid() == 0
            else ['sudo', 'loginctl', 'enable-linger', sudo_user]
        )
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=10,
            )
            ok = proc.returncode == 0
            self.ctx.dialog.msgbox(
                "Linger: " + ("OK" if ok else "FAILED"),
                (proc.stdout + proc.stderr).strip() or
                f"loginctl enable-linger {sudo_user} completed.",
            )
        except (subprocess.SubprocessError, OSError) as e:
            self.ctx.dialog.msgbox("Linger FAILED", str(e))
