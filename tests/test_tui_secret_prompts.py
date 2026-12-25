"""SEC-3: a secret typed in the TUI is masked, and a failed restore never logs a
channel link. Ported from MeshForge (tests/test_tui_password_prompts.py)."""
import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))
sys.path.insert(0, os.path.dirname(__file__))

from backend import DialogBackend, blank_secret  # noqa: E402
from handler_test_utils import make_handler_context  # noqa: E402
from utils.secret_scrub import redact_password_lines, scrub_secret  # noqa: E402

TUI = Path(__file__).resolve().parent.parent / "src" / "launcher_tui"


def _backend(result):
    be = DialogBackend.__new__(DialogBackend)
    be.backend = 'whiptail'
    be.width = 78
    be.height = 22
    be.list_height = 14
    be._status_bar = None
    be.calls = []

    def fake_run(args, timeout=None, **kw):
        be.calls.append((args, kw))
        return result

    be._run = fake_run
    return be


def test_passwordbox_is_masked_and_never_puts_a_secret_in_argv():
    be = _backend((0, "s3cret"))
    assert be.passwordbox("MQTT Password", "Enter MQTT password:") == "s3cret"
    args, _ = be.calls[0]
    i = args.index('--passwordbox')
    # text, height, width — and NOTHING after: an init value would ride argv (ps)
    assert len(args) == i + 4, args
    assert '--inputbox' not in args


def test_passwordbox_keeps_the_secrets_own_spaces():
    """A password may begin or end with a space; strip() would change it."""
    be = _backend((0, " pass word "))
    assert be.passwordbox("P", "p:") == " pass word "
    _, kw = be.calls[0]
    assert kw.get("strip") is False


def test_passwordbox_cancel_is_none():
    assert _backend((1, "")).passwordbox("P", "p:") is None


def test_run_strips_a_menu_answer_but_not_a_password(tmp_path):
    """Through the real _run and a real child, not a stand-in for it."""
    tool = tmp_path / "whiptail"
    tool.write_text("#!/bin/sh\nprintf ' a b ' >&2\n")
    tool.chmod(0o755)
    be = DialogBackend.__new__(DialogBackend)
    be.backend, be.width, be.height, be._status_bar = str(tool), 78, 22, None
    assert be.passwordbox("P", "p:") == " a b "
    assert be.inputbox("P", "p:") == "a b"


#: what a prompt asking for a SECRET says (r1: PSK / API key / private key too)
SECRET_WORDS = re.compile(r"password|passphrase|passwd|secret|\bpsk\b(?!\s*reporter)|api.?key|private.?key", re.I)  # "PSK Reporter" = the ham spotting service, not a key
#: an input-ish call: the primitive and the wrappers that forward to it
#: (r1: broker's ``_ask`` echoed the setup password past the first gate)
INPUT_CALL = re.compile(r"inputbox|^_?ask|prompt", re.I)
#: reviewed exceptions — (file, prompt substring): why it is not a secret
ALLOWED = {
    ("handlers/_meshcore_radio.py", "Channel name. Prefix with #"): "asks for the channel NAME",
}


def _strings(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [v.value for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    if isinstance(node, ast.BinOp):                     # "a" "b" / "a" + "b"
        return _strings(node.left) + _strings(node.right)
    return []


def _prompt_text(call):
    parts = [s for a in call.args[:2] for s in _strings(a)]
    parts += [s for k in call.keywords if k.arg in ("title", "text")
              for s in _strings(k.value)]
    return " ".join(parts)


def _offenders(root):
    """(rel:line, prompt) for every echoing input call that asks for a secret
    under ``root``, plus the number of files scanned (a vacuous scan is a
    finding, never a pass)."""
    found, scanned = [], 0
    for path in sorted(root.rglob("*.py")):
        scanned += 1
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            name = node.func.attr
            if name == "passwordbox" or not INPUT_CALL.search(name):
                continue
            text = _prompt_text(node)
            if not SECRET_WORDS.search(text):
                continue
            if any(rel == f and sub in text for f, sub in ALLOWED):
                continue
            found.append((f"{rel}:{node.lineno}", text[:60]))
    return found, scanned


def test_no_tui_prompt_echoes_a_secret():
    """THE GATE: an echoing prompt for a secret, anywhere in the TUI — the
    primitive or a wrapper, positional or keyword."""
    found, scanned = _offenders(TUI)
    assert scanned > 50, f"scanned only {scanned} files — wrong root?"
    assert not found, f"echoing secret prompts (use dialog.passwordbox): {found}"


def test_the_gate_catches_every_planted_shape(tmp_path):
    """A gate that never failed is not evidence: run the REAL scan over a
    planted tree carrying each shape r1 found past the first gate."""
    (tmp_path / "h.py").write_text(
        'a = self.ctx.dialog.inputbox("MQTT Password", "Enter MQTT password:")\n'
        'b = self._ask("MQTT Password", "Password for broker authentication:\\n\\n" "x")\n'
        'c = self.ctx.dialog.inputbox(title="Custom PSK", text="Enter a key")\n'
        'd = self.ctx.dialog.inputbox("Key", "Paste your API key:")\n'
        'ok1 = self.ctx.dialog.passwordbox("MQTT Password", "Enter MQTT password:")\n'
        'ok2 = self.ctx.dialog.msgbox("Password", "Password: set")\n'
        'ok3 = self.ctx.dialog.inputbox("PSK Reporter", "Your callsign:")\n')
    found, scanned = _offenders(tmp_path)
    assert scanned == 1
    assert [f.split(":")[1] for f, _ in found] == ["1", "2", "3", "4"], found


def test_the_allowlist_is_live():
    """Every reviewed exception still matches a real prompt (a stale entry
    would silently exempt whatever later lands under that text)."""
    for (f, sub), why in ALLOWED.items():
        assert sub in (TUI / f).read_text(encoding="utf-8"), (f, sub, why)


@pytest.mark.parametrize("typed,want", [(None, None), ("", ""), ("   ", ""), ("\t", ""),
                                        (" a b ", " a b "), ("pw", "pw")])
def test_blank_secret_is_the_one_blank_rule(typed, want):
    assert blank_secret(typed) == want


#: every "blank = none" prompt uses the one rule
@pytest.mark.parametrize("rel,n", [("handlers/mqtt.py", 2), ("handlers/broker.py", 2),
                                   ("handlers/gateway.py", 1)])
def test_each_blank_is_none_prompt_uses_the_one_rule(rel, n):
    src = (TUI / rel).read_text(encoding="utf-8")
    assert src.count("blank_secret(") == n and src.count("passwordbox(") == n, rel


def test_dialog_shows_stars_like_whiptail():
    """dialog's passwordbox echoes NOTHING without --insecure (no feedback
    a key landed); whiptail shows '*' per key (measured r2 on a pty)."""
    be = _backend((0, "x"))
    be.backend = 'dialog'
    be.passwordbox("P", "p:")
    args, _ = be.calls[0]
    assert args[0] == '--insecure' and args.index('--passwordbox') > 0, args
    wt = _backend((0, "x"))
    wt.passwordbox("P", "p:")
    assert '--insecure' not in wt.calls[0][0]


KEY = "00112233445566778899aabbccddeeff"


@pytest.mark.parametrize("answers,written", [([KEY, KEY], True), ([KEY, "typo"], False),
                                             ([KEY, None], False)])
def test_a_channel_key_typed_blind_is_typed_twice(answers, written):
    from handlers.channel_config import ChannelConfigHandler
    h = ChannelConfigHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog._inputbox_returns = list(answers)
    token, _ = h._read_custom_psk()
    assert bool(token) is written


# ---- Fable (channel-key posture) pre_existing CONFIRMED: a restore whose
# channel-URL apply times out put the whole URL (every channel key) in the
# ERROR log and the Restore Failed box via str(TimeoutExpired).
CHAN_URL = "https://meshtastic.org/e/#SENTINELchannelKEYS"


def _restore(tmp_path, caplog, run):
    from commands import device_backup as db
    (tmp_path / "b1.json").write_text("{}")
    fake = MagicMock(channels=[{"url": CHAN_URL}], owner={})
    with patch.object(db, "get_backup_dir", return_value=tmp_path), \
            patch.object(db.DeviceBackup, "from_dict", return_value=fake), \
            patch.object(db, "find_meshtastic_cli", return_value="/x/meshtastic"), \
            patch.object(db.subprocess, "run", side_effect=run), \
            caplog.at_level("DEBUG"):
        return db.restore_backup("b1", restore_config=False)


def test_a_restore_timeout_never_shows_or_logs_the_channel_url(tmp_path, caplog):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 30))
    result = _restore(tmp_path, caplog, run)
    assert result["success"] is False
    assert "SENTINEL" not in (result["error"] or "") and "SENTINEL" not in caplog.text
    assert "timed out" in result["error"]


def test_a_failed_url_apply_logs_its_stderr_scrubbed(tmp_path, caplog):
    def run(cmd, **kw):
        return MagicMock(returncode=1, stderr=f"Error: bad url {CHAN_URL}")
    _restore(tmp_path, caplog, run)
    assert "SENTINEL" not in caplog.text and "<channel URL>" in caplog.text


def test_scrub_secret_label():
    assert scrub_secret("x KEY y", "KEY", label="<channel URL>") == "x <channel URL> y"


# ---- Fable r1 (restore fix) -------------------------------------------------
def test_scrub_secret_skips_non_strings_and_scrubs_longest_first():
    """IMPORTANT: a corrupt backup's int/list url crashed the error path;
    nit: a prefix secret left the longer one's tail."""
    assert scrub_secret("v=5", 5, [1], None, True) == "v=5"
    assert scrub_secret("k=ABCDEF", "ABC", "ABCDEF", label="<u>") == "k=<u>"


def _restore_with(tmp_path, caplog, channels, run):
    from commands import device_backup as db
    (tmp_path / "b1.json").write_text("{}")
    fake = MagicMock(channels=channels, owner={})
    with patch.object(db, "get_backup_dir", return_value=tmp_path), \
            patch.object(db.DeviceBackup, "from_dict", return_value=fake), \
            patch.object(db, "find_meshtastic_cli", return_value="/x/meshtastic"), \
            patch.object(db.subprocess, "run", side_effect=run), \
            caplog.at_level("DEBUG"):
        return db.restore_backup("b1", restore_config=False)


def test_a_non_string_url_returns_an_error_dict_never_raises(tmp_path, caplog):
    def run(cmd, **kw):
        raise TypeError(f"bad argv {cmd!r}")
    result = _restore_with(tmp_path, caplog, [{"url": CHAN_URL}, {"url": [1, 2]}], run)
    assert isinstance(result, dict) and result["success"] is False
    assert "SENTINEL" not in result["error"] and "SENTINEL" not in caplog.text


def test_a_generic_error_carrying_argv_is_scrubbed(tmp_path, caplog):
    """r1: the generic-except scrub was pinned by no test."""
    def run(cmd, **kw):
        raise RuntimeError(repr(cmd))
    result = _restore_with(tmp_path, caplog, [{"url": CHAN_URL}], run)
    assert "SENTINEL" not in result["error"] and "<channel URL>" in result["error"]
    assert "SENTINEL" not in caplog.text


def test_a_corrupt_backup_file_returns_an_error_dict(tmp_path, caplog):
    """r1: `backup = None` before the try was unpinned (UnboundLocalError)."""
    from commands import device_backup as db
    (tmp_path / "b1.json").write_text("{not json")
    with patch.object(db, "get_backup_dir", return_value=tmp_path), \
            patch.object(db, "find_meshtastic_cli", return_value="/x/meshtastic"):
        result = db.restore_backup("b1")
    assert isinstance(result, dict) and result["success"] is False and result["error"]


@pytest.mark.parametrize("channels", [123, True, "abc", [1, 2], {"url": "x"}],
                         ids=["int", "bool", "str", "list-of-int", "dict"])
def test_a_corrupt_channels_container_returns_an_error_dict(tmp_path, caplog, channels):
    """Fable r2 IMPORTANT (CONFIRMED): the error path iterated channels
    unguarded — `channels: 123` made the HANDLER raise (HEAD returned a dict).
    list-of-int pins the per-item dict guard (r2 nit)."""
    def run(cmd, **kw):
        raise RuntimeError(repr(cmd))
    result = _restore_with(tmp_path, caplog, channels, run)
    assert isinstance(result, dict) and result["success"] is False


def test_restore_timeout_message_names_the_real_window(tmp_path, caplog):
    """r2 nits: the constant patched (so a hardcoded 30 fails), the owner
    calls exercised, and the FULL fixed message asserted (the dedicated
    TimeoutExpired branch, not the generic scrub)."""
    from commands import device_backup as db
    (tmp_path / "b1.json").write_text("{}")
    fake = MagicMock(channels=[{"url": CHAN_URL}], owner={"longName": "L", "shortName": "S"})
    got = []

    def run(cmd, **kw):
        got.append(kw["timeout"])
        if len(got) == 3:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return MagicMock(returncode=0, stderr="")
    with patch.object(db, "_RESTORE_CLI_TIMEOUT_S", 7), \
            patch.object(db, "get_backup_dir", return_value=tmp_path), \
            patch.object(db.DeviceBackup, "from_dict", return_value=fake), \
            patch.object(db, "find_meshtastic_cli", return_value="/x/meshtastic"), \
            patch.object(db.subprocess, "run", side_effect=run):
        result = db.restore_backup("b1")
    assert got == [7, 7, 7]
    assert result["error"] == "A meshtastic command timed out after 7 s (radio not answering?)"


def test_radio_info_hides_the_radios_private_key():
    """--info prints the security block; whoever reads privateKey reads the
    radio's direct messages. The public key stays: people compare it."""
    doc = '"security": {\n  "publicKey": "UFVC",\n  "privateKey": "UFJJVg==",\n  "serialEnabled": true\n}'
    out = redact_password_lines(doc)
    assert "UFJJVg" not in out and '"privateKey": "<hidden>"' in out
    assert '"publicKey": "UFVC"' in out and '"serialEnabled": true' in out


def _radio_info(monkeypatch, capsys, body):
    """Radio Info against a real child process that prints ``body``."""
    from handlers import radio_menu
    h = radio_menu.RadioMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = lambda *a, **k: None
    monkeypatch.setattr(radio_menu, "clear_screen", lambda: None)
    h._radio_run([sys.executable, "-c", body], "Radio Info", redact=True)
    return capsys.readouterr().out


def test_radio_info_hides_secrets_and_keeps_the_rest(monkeypatch, capsys):
    out = _radio_info(monkeypatch, capsys,
                      """print('Owner: me\\n"password": "hunter2",\\n"privateKey": "UFJJVg=="')""")
    assert "Owner: me" in out
    assert "hunter2" not in out and "UFJJVg" not in out


def test_radio_info_withholds_output_from_a_command_that_died(monkeypatch, capsys):
    out = _radio_info(monkeypatch, capsys,
                      """import os; os.write(1, b'"password": "hunt'); os._exit(1)""")
    assert "hunt" not in out and "withheld" in out


def test_every_info_screen_is_redacted():
    src = (TUI / "handlers" / "radio_menu.py").read_text()
    calls = [ln for ln in src.splitlines() if "_radio_run(" in ln and "--info" in ln]
    assert calls and all("redact=True" in ln for ln in calls), calls


def test_a_failed_test_message_never_shows_the_mqtt_password():
    from handlers import test_gateway_rx as rx
    cls = next(c for c in vars(rx).values()
               if isinstance(c, type) and "_publish_probe" in vars(c))
    cfg = MagicMock()
    cfg.mqtt_bridge.password, cfg.mqtt_bridge.username = "hunter2", "u"
    cfg.mqtt_bridge.broker, cfg.mqtt_bridge.port = "localhost", 1883
    with patch.object(rx.subprocess, "run",
                      return_value=MagicMock(returncode=1, stderr="bad -P hunter2\n")):
        ok, err = cls._publish_probe(cfg, "t", "p")
    assert not ok and "hunter2" not in err and "<password>" in err


def test_a_node_name_cannot_open_a_later_password():
    """Review 12-24: a node NAMED 'password':' paired with an apostrophe in a
    real password, and the rest of that password was printed."""
    doc = ('"longName": "\'password\':\'",\n"wifiPsk": "rock\'n\'ROLLwifi",\n'
           '"password": "don\'tTELLmqtt",\n"privateKey": "UFJJVg=="')
    out = redact_password_lines(doc)
    for leak in ("ROLLwifi", "TELLmqtt", "UFJJVg"):
        assert leak not in out, out


INFO = ('Nodes in mesh: {"!1": {"longName": "x"}}\n'
        'Preferences: {"wifiPsk": "wifisecret9", "privateKey": "UFJJVg=="}\n'
        'Channels:\n  Index 0: PRIMARY psk=default { "name": "Home" }\n'
        '  Index 1: SECONDARY psk=secret { "name": "Ops" }\n')


@pytest.mark.parametrize("ok,raw,message,want", [
    (True, INFO, "", "Ops"),
    (True, INFO.replace("Index 1", "Index 2"), "", "disabled"),
    (True, "Owner: x\nIndex 1: SECONDARY psk=default {}\n" + INFO, "", "Ops"),
    (False, INFO[:80], "Command failed: " + INFO[:80].strip(), "withheld"),
    (False, "", "Command failed: no radio", "no radio"),
])
def test_view_channel_shows_that_channel_and_no_secret(ok, raw, message, want):
    from commands import meshtastic as mesh_cmd
    from handlers.channel_config import ChannelConfigHandler
    h = ChannelConfigHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    with patch.object(mesh_cmd, "get_channel_info",
                      return_value=MagicMock(success=ok, raw=raw, message=message)):
        h._view_single_channel(1)
    shown = h.ctx.dialog.msgbox.call_args[0][1]
    assert want in shown and "wifisecret" not in shown and "UFJJVg" not in shown
    assert "Home" not in shown


def test_radio_info_that_hangs_shows_no_partial_output(capsys):
    from handlers import radio_menu
    h = radio_menu.RadioMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.wait_for_enter = lambda *a, **k: None
    boom = subprocess.TimeoutExpired(["x"], 30, output=b'"password": "hunt', stderr=b"slow \xff radio")
    with patch.object(radio_menu, "clear_screen"), \
            patch.object(radio_menu.subprocess, "run", side_effect=boom):
        h._radio_run(["x"], "Radio Info", redact=True)
    out = capsys.readouterr().out
    assert "hunt" not in out and "withheld" in out and "slow" in out
