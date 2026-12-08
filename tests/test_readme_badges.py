"""README badges must MEASURE, not assert (DOC-SHOW slice 1, MeshForge
ROADMAP, operator 12-08).

Found 12-03 (README design audit): the README carried a static shields.io
``tests-passing`` badge — green whether or not a single test passed. A
front-page claim with no measurement behind it breaks the honesty contract
the rest of the README keeps. A tests/build/CI badge is allowed only as the
GitHub Actions badge of a workflow that exists in this repo.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"

STATUS_WORDS = re.compile(r"\b(tests?|build|ci|passing|coverage)\b", re.IGNORECASE)
IMG_SRC = re.compile(r'<img[^>]*\bsrc="([^"]+)"[^>]*>|!\[[^\]]*\]\(([^)\s]+)\)')
ACTIONS_BADGE = re.compile(
    r"^https://github\.com/Nursedude/meshanchor/actions/workflows/([\w.-]+\.ya?ml)/badge\.svg")


def _status_badges():
    text = README.read_text(encoding="utf-8")
    out = []
    for m in IMG_SRC.finditer(text):
        src = m.group(1) or m.group(2)
        tag = m.group(0)
        if "shields.io" in src or "badge" in src:
            if STATUS_WORDS.search(src) or STATUS_WORDS.search(tag):
                out.append(src)
    return out


def test_no_static_status_badge():
    static = [s for s in _status_badges() if not ACTIONS_BADGE.match(s)]
    assert not static, (
        "README shows a test/build status badge that measures nothing: "
        f"{static} — use the GitHub Actions workflow badge, or remove it")


def test_actions_badges_point_at_real_workflows():
    for src in _status_badges():
        m = ACTIONS_BADGE.match(src)
        if m:
            wf = ROOT / ".github" / "workflows" / m.group(1)
            assert wf.is_file(), f"README badge points at a workflow that does not exist: {wf}"
