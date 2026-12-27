"""TUI: the community feed (CS-1 outward leg) - status, setup, on, off.

The daemon owns the feed; this screen edits its settings and reads its word
from daemon_status.json. Every change needs a daemon restart, and says so.
"""

from backend import blank_secret


class MeshCoreFeedMenuMixin:
    _FEED_TITLE = "Community Feed"
    _FEED_TAGS = {"ok": "OK", "off": "OFF", "bad": "FAULT", "unknown": "UNKNOWN"}
    _FEED_NOTICE = (
        "This sends every MeshCore packet our radio hears to\n"
        "{server}, over {how}.\n\n"
        "PUBLIC there: this radio's name and key, and when and by\n"
        "which route each packet was heard. Encrypted messages stay\n"
        "encrypted.\n\n"
        "Nothing comes back in. If that server fails, our own mesh\n"
        "carries on. Turn the feed on?")

    def _feed_status_summary(self, unit_state=None) -> str:
        try:
            from gateway.meshcore_feed import feed_line
            from gateway.meshcore_observer_status import read_observer
            tone, line = feed_line(read_observer(unit_state=unit_state))
        except Exception as e:
            tone, line = "unknown", f"UNKNOWN: {type(e).__name__}: {e}"
        return " ".join(f"Feed [{self._FEED_TAGS.get(tone, 'UNKNOWN')}]: {line}".split())

    def _feed_config(self):
        """The gateway config, or None after saying why (never defaults that
        a later save would write over the real file)."""
        try:
            from gateway.config import GatewayConfig
            cfg = GatewayConfig.load()
            why = cfg.load_error
        except Exception as e:
            cfg, why = None, f"{type(e).__name__}: {e}"
        if why:
            self.ctx.dialog.msgbox(self._FEED_TITLE,
                                   f"The gateway config cannot be read, so nothing was changed:\n{why}")
            return None
        return cfg

    def _feed_save(self, cfg, done: str) -> bool:
        if not cfg.save():
            self.ctx.dialog.msgbox(self._FEED_TITLE, "Could not save the gateway config. Nothing was changed.")
            return False
        self._feed_offer_restart(done)
        return True

    def _feed_offer_restart(self, done: str) -> None:
        if self._daemon_unit_state() != "active":     # never start what is stopped
            self.ctx.dialog.msgbox(self._FEED_TITLE,
                                   f"{done}\n\nThe MeshAnchor daemon is not running. "
                                   "It takes effect\nthe next time you start it.")
            return
        if self.ctx.dialog.yesno(self._FEED_TITLE,
                                 f"{done}\n\nIt takes effect when the MeshAnchor daemon restarts.\n"
                                 "Chat and the bridge pause for a few seconds.\n\nRestart it now?"):
            self._daemon_restart()

    def _meshcore_feed_menu(self):
        while True:
            cfg = self._feed_config()
            if cfg is None:
                return
            mc = cfg.meshcore
            server = (f"{mc.feed_host}:{mc.feed_port}, "
                      f"{'TLS' if mc.feed_tls else 'not encrypted'}") if mc.feed_host else "not set"
            choice = self.ctx.dialog.menu(
                self._FEED_TITLE,
                f"{self._feed_status_summary(self._daemon_unit_state())}\nServer: {server}\n"
                f"Saved setting: feed {'on' if mc.feed_enabled else 'off'}, "
                f"observer {'on' if mc.observer_enabled else 'off'}, "
                f"region {mc.observer_iata or 'not set'}",
                [("server", "Server              host, port, encryption"),
                 ("login", "Login               the community's observer login"),
                 ("region", "Region code         nearest airport, 3 letters"),
                 ("on", "Turn on"),
                 ("off", "Turn off            the local observer keeps running"),
                 ("back", "Back")])
            if choice is None or choice == "back":
                return
            {"server": self._feed_set_server, "region": self._feed_set_region,
             "on": self._feed_turn_on, "off": self._feed_turn_off,
             "login": lambda _cfg: self._feed_set_login()}[choice](cfg)

    def _feed_set_server(self, cfg):
        from gateway.meshcore_feed import target_error
        mc, dlg = cfg.meshcore, self.ctx.dialog
        host = dlg.inputbox(self._FEED_TITLE, "Server name (in Hawaii: corescope.hawaiimesh.net)",
                            init=mc.feed_host)
        if host is None:
            return
        port = dlg.inputbox(self._FEED_TITLE, "MQTT port (in Hawaii: 1884)", init=str(mc.feed_port))
        if port is None:
            return
        host, port = host.strip(), port.strip()
        number = int(port) if port.isascii() and port.isdigit() else None
        why = target_error(host, number)
        if why:
            dlg.msgbox(self._FEED_TITLE, f"Not saved: {why}.")
            return
        plain = ("plain", "Not encrypted")
        tls = ("tls", "Encrypted (TLS)     only if the server offers it on this port")
        pick = dlg.menu(self._FEED_TITLE,
                        "Encrypt the connection?\n\nWith TLS on and refused, the feed stays down;\n"
                        "it never falls back to unencrypted.",
                        [tls, plain] if mc.feed_tls else [plain, tls])
        if pick not in ("plain", "tls"):
            return
        new = (host, number, pick == "tls")
        # A running feed was agreed to for ONE server and ONE kind of link.
        if (mc.feed_enabled and new != (mc.feed_host, mc.feed_port, mc.feed_tls)
                and not self._feed_agreed(*new)):
            return
        mc.feed_host, mc.feed_port, mc.feed_tls = new
        self._feed_save(cfg, f"Saved: {host}:{number}, {'TLS' if new[2] else 'not encrypted'}.")

    def _feed_agreed(self, host, port, tls) -> bool:
        return self.ctx.dialog.yesno(
            self._FEED_TITLE,
            self._FEED_NOTICE.format(server=f"{host}:{port}",
                                     how="TLS" if tls else "an UNENCRYPTED connection"),
            default_no=True) is True

    def _feed_set_login(self):
        from gateway.meshcore_feed import save_login
        dlg = self.ctx.dialog
        user = dlg.inputbox(self._FEED_TITLE, "Observer username (from the community's guide)")
        if user is None:
            return
        pw = blank_secret(dlg.passwordbox(self._FEED_TITLE, "Observer password"))
        if pw is None:
            return
        if not user.strip() or not pw:
            dlg.msgbox(self._FEED_TITLE, "Not saved: a username and a password are both needed.")
            return
        try:
            save_login(user.strip(), pw)
        except OSError as e:
            dlg.msgbox(self._FEED_TITLE, f"Could not save the login: {type(e).__name__}")
            return
        self._feed_offer_restart("Login saved in its own private file.")

    def _feed_set_region(self, cfg):
        from gateway.meshcore_observer import is_valid_iata
        code = self.ctx.dialog.inputbox(self._FEED_TITLE, "Nearest airport code, 3 letters (Hilo: ITO)",
                                        init=cfg.meshcore.observer_iata)
        if code is None:
            return
        code = code.strip().upper()
        if not is_valid_iata(code):
            self.ctx.dialog.msgbox(self._FEED_TITLE, "Not saved: the code is 3 letters, like ITO.")
            return
        cfg.meshcore.observer_iata = code
        self._feed_save(cfg, f"Saved: region {code}.")

    def _feed_turn_on(self, cfg):
        from gateway.meshcore_feed import read_login, target_error
        from gateway.meshcore_observer import is_valid_iata
        mc = cfg.meshcore
        missing = []
        if target_error(mc.feed_host, mc.feed_port):
            missing.append("Server")
        if read_login()[0] is None:
            missing.append("Login")
        if not is_valid_iata(mc.observer_iata):
            missing.append("Region code")
        if missing:
            self.ctx.dialog.msgbox(self._FEED_TITLE, f"Not turned on. Set first: {', '.join(missing)}.")
            return
        if not self._feed_agreed(mc.feed_host, mc.feed_port, mc.feed_tls):
            return
        mc.feed_enabled = mc.observer_enabled = True     # it sends what the observer hears
        self._feed_save(cfg, "Saved: feed on.")

    def _feed_turn_off(self, cfg):
        cfg.meshcore.feed_enabled = False
        self._feed_save(cfg, "Saved: feed off. The local observer is unchanged.")
