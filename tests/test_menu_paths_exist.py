"""A screen may only send people to a menu that exists."""
import ast
import re
from pathlib import Path

import pytest

from handlers.updates import UpdatesHandler

_WRONG_SETTINGS = re.compile(
    # there is no menu called just "Settings"; the last one is Meshtastic's own app
    r"(?<!MeshAnchor )(?<!RNS )Settings\s*(?:>|→|->)(?!\s*Module)")


def _wrong_paths(source):
    """Lines of the strings in `source` that name it. Parsed, so a path split over
    two literals, or around an f-string value, is still one string."""
    bad = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if _WRONG_SETTINGS.search(text):
            bad.append(node.lineno)
    return sorted(set(bad))


def test_no_screen_names_a_settings_menu_that_does_not_exist():
    """2026-12-28: port of the MeshForge check; "Settings > ..." is no menu here either."""
    src = Path(__file__).resolve().parent.parent / "src"
    bad = {str(p.relative_to(src)): n for p in sorted(src.rglob("*.py"))
           if (n := _wrong_paths(p.read_text(encoding="utf-8")))}
    assert bad == {}


@pytest.mark.parametrize("source", [
    'x = "see Settings > Updates"', 'x = ("choose it in Settings > "\n     "Meshtastic Connection")',
    'x = f"{a} Settings > "\\\n    f"Updates"', 'x = "TUI Settings → Updates"'])
def test_the_menu_check_sees_a_planted_wrong_path(source):
    assert _wrong_paths(source)


def test_the_menus_named_instead_do_exist():
    from handlers.settings import SettingsHandler
    main = (Path(__file__).resolve().parent.parent / "src/launcher_tui/main.py").read_text(encoding="utf-8")
    assert '"5", "Configuration ' in main
    for handler, label in ((UpdatesHandler, "Software Updates "), (SettingsHandler, "MeshAnchor Settings ")):
        assert handler.menu_section == "configuration"
        assert handler.__new__(handler).menu_items()[0][1].startswith(label)
