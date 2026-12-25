"""A finished meshtasticd install says so, and keeps the package's own unit.

Until 2026-12-25 four places imported ``core.meshtasticd_config``, a module
MeshAnchor dropped at the split: a SUCCESSFUL install ended in "Installation
failed", and the next lines would have hidden the package's unit behind one
that runs as root.
"""
import ast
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
                        pkg=tmp_path / "pkg.service", ran=[], fail=None)
    b.conf.write_text("Lora:\n  Module: auto\n")
    b.pkg.write_text("[Service]\nUser=meshtasticd\n")
    monkeypatch.setattr(setup, "MAIN_CONFIG", b.conf)
    monkeypatch.setattr(setup, "LOCAL_UNIT", b.local)
    monkeypatch.setattr(setup, "PACKAGE_UNITS", (b.pkg,))
    monkeypatch.setattr(setup, "_sudo_cmd", lambda c: c)

    def write(path, content):
        Path(path).write_text(content)
        return True, "wrote"

    def run(argv, **k):
        b.ran.append(list(argv))
        if b.fail and b.fail in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="refused")
        if argv[0] == "rm":
            Path(argv[-1]).unlink()
        return SimpleNamespace(returncode=0, stdout="/usr/bin/meshtasticd", stderr="")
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
    assert box.ran == [] and not box.local.exists()


def test_an_existing_unit_is_never_replaced(box):
    box.local.write_text(ROOT_UNIT)
    assert setup.settle_unit()[0]
    assert box.local.read_text() == ROOT_UNIT and box.ran == []


def test_placeholder_gives_way_to_the_package_unit(box):
    box.local.write_text(PLACEHOLDER)
    assert setup.settle_unit()[0]
    assert not box.local.exists()
    assert box.ran[1:] == [["systemctl", "daemon-reload"],
                           ["systemctl", "reenable", "meshtasticd"]]


def test_placeholder_stays_when_nothing_can_replace_it(box):
    box.local.write_text(PLACEHOLDER)
    box.pkg.unlink()
    assert not setup.settle_unit()[0]
    assert box.local.exists() and box.ran == []


def test_no_unit_anywhere_is_a_failure(box):
    box.pkg.unlink()
    assert not setup.settle_unit()[0]


@pytest.mark.parametrize("step", ["rm", "daemon-reload", "reenable"])
def test_a_failed_step_is_reported(box, step):
    box.local.write_text(PLACEHOLDER)
    box.fail = step
    ok, msg = setup.settle_unit()
    assert not ok and "refused" in msg


def _install(box, enable=(True, "ok")):
    from handler_test_utils import make_handler_context
    from handlers import service_menu
    h = service_menu.ServiceMenuHandler()
    h.set_context(make_handler_context())
    h.ctx.dialog = MagicMock()
    en = MagicMock(return_value=enable)
    real = Path
    with patch.object(service_menu, "enable_service", en), \
         patch.object(service_menu, "Path",
                      lambda p: real(box.conf.parent) / "none" if "usb-serial" in str(p) else real(p)):
        h._install_native_meshtasticd()
    return h.ctx.dialog.msgbox.call_args.args[:2], en


def test_a_finished_install_says_success(box):
    (title, text), en = _install(box)
    assert title == "Success", text
    assert "stops again unless" in text and "available.d" in text
    en.assert_called_once_with("meshtasticd", start=True)
    assert not box.local.exists()


def test_a_service_that_does_not_start_is_not_a_success(box):
    (title, text), _ = _install(box, enable=(False, "unit is masked"))
    assert title != "Success" and "unit is masked" in text


def test_install_without_any_unit_starts_nothing(box):
    box.pkg.unlink()
    (title, text), en = _install(box)
    assert title != "Success" and "no service file" in text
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
        return SimpleNamespace(returncode=0, stdout="/usr/bin/meshtasticd", stderr="")
    with patch("subprocess.run", run), patch.object(orch, "_sudo_write") as write:
        assert o._fix_stale_placeholder("meshtasticd") is True
    write.assert_not_called()
    assert not box.local.exists()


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
