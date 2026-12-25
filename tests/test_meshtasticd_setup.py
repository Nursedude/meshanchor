"""A finished meshtasticd install says so, and keeps the package's own unit.

Until 2026-12-25 four places imported ``core.meshtasticd_config``, a module
MeshAnchor dropped at the split: a SUCCESSFUL install ended in "Installation
failed", and the next lines would have hidden the package's unit behind one
that runs as root.
"""
import ast
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
for _p in (SRC, SRC / "launcher_tui", Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from utils import meshtasticd_setup as setup  # noqa: E402

PLACEHOLDER = ('[Unit]\nDescription=x\n[Service]\nType=oneshot\n'
               'ExecStart=/bin/echo "No radio detected."\n')
ROOT_UNIT = ("[Service]\nUser=root\n"
             "ExecStart=/usr/bin/meshtasticd -c /etc/meshtasticd/config.yaml\n")


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake /etc + /usr/lib; privileged commands act on it and are recorded."""
    etc = tmp_path / "etc"
    etc.mkdir()
    b = SimpleNamespace(conf=etc / "config.yaml", local=tmp_path / "local.service",
                        pkg=tmp_path / "pkg.service", ran=[], fail=None,
                        hang=None, enabled=True, pids=["41"])
    b.conf.write_text("Lora:\n  Module: auto\n")
    b.pkg.write_text("[Service]\nUser=meshtasticd\n")
    monkeypatch.setattr(setup, "MAIN_CONFIG", b.conf)
    monkeypatch.setattr(setup, "LOCAL_UNIT", b.local)
    monkeypatch.setattr(setup, "PACKAGE_UNITS", (b.pkg,))
    monkeypatch.setattr(setup, "ROOT_NODE", tmp_path / "no-node-in-roots-home")
    monkeypatch.setattr(setup, "HOME", tmp_path / "home")
    monkeypatch.setattr(setup, "_sudo_cmd", lambda c: c)

    def write(path, content):
        Path(path).write_text(content)
        return True, "wrote"

    def run(argv, **k):
        b.ran.append(list(argv))
        if b.fail and b.fail in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="refused")
        if b.hang and b.hang in argv:
            raise subprocess.TimeoutExpired(argv, 30)
        if argv[0] == "rm":
            Path(argv[-1]).unlink()
        if argv[0] == "test":
            return SimpleNamespace(returncode=0 if Path(argv[-1]).exists() else 1, stdout="", stderr="")
        if "is-enabled" in argv:
            return SimpleNamespace(returncode=0 if b.enabled else 1, stdout="", stderr="")
        if argv[:3] == ["systemctl", "show", "-p"]:
            assert argv[3:] == ["MainPID", "--value", "meshtasticd"], argv
            pid = b.pids.pop(0) if len(b.pids) > 1 else b.pids[0]
            return SimpleNamespace(returncode=0, stdout=pid + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="/usr/bin/meshtasticd", stderr="")
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    monkeypatch.setattr(setup, "_sudo_write", write)
    monkeypatch.setattr("subprocess.run", run)
    return b


def test_config_is_kept_and_filled_only_when_missing_or_empty(box):
    before = box.conf.read_text()
    assert setup.ensure_main_config()[0] and box.conf.read_text() == before
    for prepare in (box.conf.unlink, lambda: box.conf.write_text("\n")):
        prepare()
        assert setup.ensure_main_config()[0]
        assert "Module: auto" in box.conf.read_text()


def test_config_without_the_package_is_a_failure(box):
    box.conf.unlink()
    box.conf.parent.rmdir()
    ok, msg = setup.ensure_main_config()
    assert not ok and "not installed" in msg


def test_package_unit_is_used_untouched(box):
    assert setup.settle_unit()[0]
    assert not box.local.exists()
    # a reload that failed half-way through an earlier repair is made good
    assert ["systemctl", "daemon-reload"] in box.ran and not any("reenable" in c for c in box.ran)
    box.fail = "daemon-reload"
    assert not setup.settle_unit()[0]


def test_an_existing_unit_is_never_replaced(box):
    box.local.write_text(ROOT_UNIT)
    assert setup.settle_unit()[0]
    assert box.local.read_text() == ROOT_UNIT and box.ran == [["systemctl", "daemon-reload"]]


def test_placeholder_gives_way_to_the_package_unit(box):
    box.local.write_text(PLACEHOLDER)
    assert setup.settle_unit()[0]
    assert not box.local.exists()
    did = [c for c in box.ran if c[0] in ("systemctl", "rm")]
    assert did == [["systemctl", "is-enabled", "meshtasticd"],
                   ["systemctl", "stop", "meshtasticd"],
                   ["rm", "-f", str(box.local)],
                   ["systemctl", "daemon-reload"],
                   ["systemctl", "reenable", "meshtasticd"]]


def test_the_repair_does_not_switch_on_start_at_boot(box):
    box.local.write_text(PLACEHOLDER)
    box.enabled = False
    assert setup.settle_unit()[0]
    assert not any("enable" in c or "reenable" in c for c in box.ran)


@pytest.mark.parametrize("line", [
    "User=root", "User = root", "ExecStart=/usr/bin/meshtasticd",
    "ExecStart = /usr/bin/meshtasticd", "Group=root", "Environment=HOME=/root"])
def test_a_dropin_that_picks_the_command_or_user_is_kept(box, line):
    box.local.write_text(PLACEHOLDER)
    folder = box.local.with_name(box.local.name + ".d")
    folder.mkdir()
    (folder / "20-gate.conf").write_text("[Service]\nExecStartPre=/bin/true\n")
    (folder / "override.conf").write_text(f"[Service]\n{line}\n")
    assert setup.settle_unit()[0]
    assert box.local.exists() and box.ran == [["systemctl", "daemon-reload"]]


def test_a_gate_dropin_does_not_keep_the_placeholder(box):
    box.local.write_text(PLACEHOLDER)
    folder = box.local.with_name(box.local.name + ".d")
    folder.mkdir()
    (folder / "20-gate.conf").write_text("[Service]\nExecStartPre=/bin/true\n")
    assert setup.settle_unit()[0] and not box.local.exists()


def test_a_masked_service_is_left_masked_and_said(box):
    box.local.symlink_to("/dev/null")
    ok, msg = setup.settle_unit()
    assert not ok and "masked" in msg
    assert box.local.is_symlink() and box.ran == []


def test_empty_dangling_and_unreadable_units_are_never_removed(box, tmp_path):
    box.local.write_text("")
    assert setup.settle_unit()[0] and box.local.exists()
    box.local.unlink()
    box.local.symlink_to(tmp_path / "gone")
    assert not setup.settle_unit()[0] and box.local.is_symlink()
    box.local.unlink()
    box.local.write_bytes(b"\xff\xfe")
    assert not setup.settle_unit()[0] and box.local.exists()
    assert all(c == ["systemctl", "daemon-reload"] for c in box.ran)


@pytest.mark.parametrize("text, expected", [
    ("ExecStart=/bin/echo SPI radios require native", True),
    ("ExecStart=/bin/echo a\nExecStart=/usr/bin/meshtasticd", False),
    ("ExecStart=/usr/bin/meshtasticd --echo", False),
    ("[Service]\n", False)])
def test_what_counts_as_a_placeholder(text, expected):
    assert setup.is_placeholder(text) is expected


@pytest.mark.parametrize("pids, expected", [
    (["41"], True), (["0"], False), (["41", "0"], False), (["41", "57"], False),
    (["", "41"], None), (["41", ""], None)])
def test_running_means_the_same_process_after_a_wait(box, monkeypatch, pids, expected):
    box.pids = list(pids)
    slept = []
    monkeypatch.setattr(setup.time, "sleep", slept.append)
    assert setup.stays_running() is expected
    if pids[0] == "41":
        assert slept and slept[0] > 3  # longer than the unit's RestartSec


def test_a_refused_status_read_is_not_a_verdict(box):
    box.fail = "show"
    assert setup.stays_running() is None
    (title, text), _ = _install(box)
    assert title != "Success" and "could not be checked" in text


def test_reads_need_no_privilege(box, monkeypatch):
    monkeypatch.setattr(setup, "_sudo_cmd", lambda c: ["sudo"] + c)
    setup.stays_running()
    assert box.ran and not any("sudo" in c for c in box.ran)


def test_usb_config_in_a_closed_directory_goes_to_sudo(box, monkeypatch):
    def closed(self, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "exists", closed)
    box.fail = "rm"
    ok, msg = setup.remove_usb_config()
    assert not ok and "refused" in msg


def test_a_dangling_usb_config_link_is_removed(box, tmp_path):
    (box.conf.parent / "config.d").mkdir()
    link = box.conf.parent / "config.d" / "usb-serial.yaml"
    link.symlink_to(tmp_path / "gone")
    assert setup.remove_usb_config()[0] and not link.is_symlink()


def test_privileged_commands_ask_for_privilege(box, monkeypatch):
    monkeypatch.setattr(setup, "_sudo_cmd", lambda c: ["sudo"] + c)
    setup._run(["systemctl", "daemon-reload"])
    assert box.ran == [["sudo", "systemctl", "daemon-reload"]]


def test_placeholder_stays_when_nothing_can_replace_it(box, monkeypatch):
    box.local.write_text(PLACEHOLDER)
    box.pkg.unlink()
    monkeypatch.setattr(setup.shutil, "which", lambda n: None)
    assert not setup.settle_unit()[0]
    assert box.local.read_text() == PLACEHOLDER


def test_no_unit_anywhere_is_a_failure(box, monkeypatch):
    box.pkg.unlink()
    monkeypatch.setattr(setup.shutil, "which", lambda n: None)
    assert not setup.settle_unit()[0]


@pytest.mark.parametrize("step", ["stop", "rm", "daemon-reload", "reenable"])
def test_a_failed_step_is_reported(box, step):
    box.local.write_text(PLACEHOLDER)
    box.fail = step
    ok, msg = setup.settle_unit()
    assert not ok and "refused" in msg
    box.local.write_text(PLACEHOLDER)
    box.fail, box.hang = None, step
    assert not setup.settle_unit()[0]


def _install(box, enable=(True, "ok")):
    from handler_test_utils import make_handler_context
    from handlers import service_menu
    h = service_menu.ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    en = MagicMock(return_value=enable)
    real_write = Path.write_text

    def only_tmp(self, *a, **k):
        assert not str(self).startswith("/etc"), f"wrote {self}"
        return real_write(self, *a, **k)
    with patch.object(service_menu, "enable_service", en), \
         patch("utils.service_check._sudo_write",
               MagicMock(side_effect=AssertionError("the install wrote a file itself"))), \
         patch.object(Path, "write_text", only_tmp):
        h._install_native_meshtasticd()
    return h.ctx.dialog.msgbox.call_args.args[:2], en


def test_a_finished_install_says_success(box):
    (title, text), en = _install(box)
    assert title == "Success", text
    assert "package's own service" in text and "available.d" in text
    en.assert_called_once_with("meshtasticd", start=True)
    assert not box.local.exists()


def test_a_service_that_does_not_start_is_not_a_success(box):
    (title, text), _ = _install(box, enable=(False, "unit is masked"))
    assert title != "Success" and "unit is masked" in text


def test_a_daemon_that_does_not_stay_up_is_not_a_success(box):
    box.pids = ["41", "57"]
    (title, text), _ = _install(box)
    assert title != "Success" and "does not stay running" in text


def _usb(box):
    (box.conf.parent / "config.d").mkdir()
    usb = box.conf.parent / "config.d" / "usb-serial.yaml"
    usb.write_text("Serial:\n")
    return usb


def test_install_removes_the_usb_config_with_privilege(box):
    usb = _usb(box)
    (title, text), _ = _install(box)
    assert title == "Success", text
    assert not usb.exists() and ["rm", "-f", str(usb)] in box.ran


def test_a_usb_config_that_stays_is_said(box):
    _usb(box)
    box.fail = "rm"
    (title, text), en = _install(box)
    assert title != "Success" and "was not removed" in text
    en.assert_called_once()
    (title, text), restart = _fix_spi(box, True)
    assert title == "Fix failed" and "was not removed" in text
    restart.assert_not_called()


def test_a_config_that_cannot_be_written_is_said(box, monkeypatch):
    box.conf.unlink()
    monkeypatch.setattr(setup, "_sudo_write", lambda *a: (False, "read-only file system"))
    (title, text), _ = _install(box)
    assert title != "Success" and "read-only" in text


def test_install_without_any_unit_starts_nothing(box, monkeypatch):
    box.pkg.unlink()
    monkeypatch.setattr(setup.shutil, "which", lambda n: None)
    (title, text), en = _install(box)
    assert title != "Success" and "no service can start one" in text
    en.assert_not_called()


def _fix_spi(box, has_native):
    from handler_test_utils import make_handler_context
    from handlers import service_menu
    h = service_menu.ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    h.ctx.dialog.yesno.return_value = False
    real = Path
    with patch.object(service_menu, "Path",
                      lambda p: real(box.conf.parent) if str(p) == "/etc/meshtasticd" else real(p)), \
         patch.object(service_menu, "apply_config_and_restart",
                      MagicMock(return_value=(True, "ok"))) as restart:
        h._fix_spi_config(has_native)
    return h.ctx.dialog.msgbox.call_args.args[:2], restart


def test_spi_fix_creates_a_missing_config_and_restarts(box):
    box.conf.unlink()
    (title, text), restart = _fix_spi(box, True)
    assert title == "Config Fixed", text
    assert box.conf.exists()
    restart.assert_called_once()


def test_spi_fix_stops_when_the_config_cannot_be_written(box, monkeypatch):
    box.conf.unlink()
    monkeypatch.setattr(setup, "_sudo_write", lambda *a: (False, "read-only file system"))
    (title, text), restart = _fix_spi(box, True)
    assert title == "Fix failed" and "read-only" in text
    restart.assert_not_called()


def test_orchestrator_uses_the_package_unit_over_a_root_one(box):
    from core import orchestrator as orch
    o = orch.ServiceOrchestrator.__new__(orch.ServiceOrchestrator)
    o.SERVICES = {"meshtasticd": orch.ServiceConfig(
        name="meshtasticd", systemd_name="meshtasticd", check_binary="meshtasticd")}
    box.local.write_text(PLACEHOLDER)

    def run(argv, **k):
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stdout='ExecStart=/bin/echo "x"', stderr="")
        if argv[0] == "rm":
            Path(argv[-1]).unlink()
        return SimpleNamespace(returncode=1 if argv[0] == "test" else 0,
                               stdout="/usr/bin/meshtasticd", stderr="")
    with patch("subprocess.run", run), patch.object(setup, "_sudo_write") as write:
        assert o._fix_stale_placeholder("meshtasticd") is True
        assert not box.local.exists()
        box.local.write_text(PLACEHOLDER)
        with patch.object(setup, "settle_unit", return_value=(False, "x")):
            assert o._fix_stale_placeholder("meshtasticd") is False
    write.assert_not_called()


# --- the class: an import of a module that is not in this tree -------------

_CATCHES = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
#: Broad handlers around a dropped module, each read by hand 2026-12-25: they
#: fall back quietly (web_client: its phantom-node check never runs here).
#: A new one must name ImportError. May only shrink.
_BROAD_OK = {
    ("launcher_tui/handlers/web_client.py", "utils.meshtastic_http"),
    ("launcher_tui/handlers/dashboard.py", "utils.meshtastic_http"),
    ("utils/_map_meshtastic_proxy.py", "utils.meshtastic_http"),
    ("utils/device_config_store.py", "core.meshtastic_cli"),
    ("utils/map_data_service.py", "utils.geo_filter"),
}


def _unguarded_missing(src):
    roots = [src, src / "launcher_tui"]
    tops = {p.stem for r in roots if r.is_dir() for p in r.iterdir()
            if p.suffix == ".py" or (p.is_dir() and any(p.glob("*.py")))}

    def exists(mod):
        return any(r.joinpath(*mod.split(".")).with_suffix(".py").exists()
                   or r.joinpath(*mod.split(".")).is_dir() for r in roots)

    def names(t):
        if t is None:
            return {"BaseException"}
        items = t.elts if isinstance(t, ast.Tuple) else [t]
        return {getattr(i, "id", getattr(i, "attr", "")) for i in items}

    found = set()

    def walk(node, caught, rel):
        if isinstance(node, ast.Try):
            inner = set().union(*(names(h.type) for h in node.handlers)) & _CATCHES \
                if node.handlers else set()
            for c in node.body:
                walk(c, inner or caught, rel)
            for c in node.handlers + node.orelse + node.finalbody:
                walk(c, caught, rel)
            return
        mods = []
        if isinstance(node, ast.ImportFrom) and not node.level and node.module:
            mods = [node.module]
        elif isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        for m in mods:
            if m.split(".")[0] in tops and not exists(m) \
                    and not caught & {"ImportError", "ModuleNotFoundError"}:
                found.add((rel, m))
        for c in ast.iter_child_nodes(node):
            walk(c, caught, rel)

    for f in sorted(src.rglob("*.py")):
        walk(ast.parse(f.read_text()), set(), f.relative_to(src).as_posix())
    return found


def test_no_import_of_a_dropped_module_goes_unnoticed():
    assert _unguarded_missing(SRC) == _BROAD_OK


def test_the_import_check_can_fail(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "a.py").write_text(
        "def f():\n    try:\n        from core.gone import X\n"
        "    except Exception as e:\n        print(e)\n"
        "try:\n    from core.gone2 import Y\nexcept ImportError:\n    Y = None\n")
    assert _unguarded_missing(tmp_path) == {("core/a.py", "core.gone")}
