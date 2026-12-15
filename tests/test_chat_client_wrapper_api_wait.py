"""The MeshCore chat pane waits for the daemon's API instead of probing once.

2026-12-15 09:27, meshanchor-server, during the mf.1 fork roll: the ordered
rnsd restart brought meshanchor-daemon and meshcore-chat back together.
systemd reported the daemon "Started" at 09:27:35.8 (Type=simple = no
readiness), the chat wrapper probed :8081 at ~09:27:37, and the daemon only
logged ``ConfigAPI server starting on 127.0.0.1:8081`` at 09:27:40.1. One
probe, one miss → exit 87 → the unit failed and Restart= brought it back 5 s
later. The unit's ``After=meshanchor-daemon.service`` could not help: a USER
manager cannot order against a SYSTEM unit (same lesson as the MeshChatX
rnsd wait, tests/test_meshchatx_wrapper_rnsd_wait.py).

The danger is not the one restart: StartLimitBurst=5 in 300 s at RestartSec=5
parks the unit for good if the API takes longer than ~25 s (slow boot, a
cold node cache on an SD card) — the pane then stays dead and says nothing.

Runs the real wrapper with a stub ``curl`` and a stub interpreter, so no
test touches this box's daemon or starts the real chat client.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "templates" / "python" / "chat_client_wrapper.sh"
UNIT = REPO_ROOT / "templates" / "systemd" / "meshcore-chat-user.service"


def write_stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def run_wrapper(tmp_path, fail_first: int, wait_s: str = "4"):
    """curl fails its first ``fail_first`` calls, then answers."""
    home = tmp_path / "home"
    (home / ".config" / "meshanchor").mkdir(parents=True, exist_ok=True)
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    count = tmp_path / "curl.n"
    write_stub(stubs / "curl",
               f'n=$(cat {count} 2>/dev/null || echo 0)\n'
               f'echo $((n+1)) > {count}\n'
               f'[ "$n" -ge {fail_first} ]\n')
    # logger: the wrapper's journal witness. Stubbed so no test writes this
    # box's real journal; the stub records what would have been logged.
    write_stub(stubs / "logger",
               f'printf "%s\\n" "$*" >> {tmp_path}/logger.out\n')
    py = tmp_path / "python"
    write_stub(py, 'echo "CLIENT-STARTED $*"\n')
    script = tmp_path / "wrapper.sh"
    script.write_text(WRAPPER.read_text()
                      .replace("/opt/meshanchor/venv/bin/python", str(py)))
    env = {"HOME": str(home),
           "PATH": f"{stubs}:" + os.environ.get("PATH", "/usr/bin:/bin"),
           "MESHANCHOR_CHAT_API_WAIT_S": wait_s}
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True,
                       text=True, timeout=30)
    calls = int(count.read_text()) if count.exists() else 0
    logged = tmp_path / "logger.out"
    r.logged = logged.read_text() if logged.exists() else ""
    return r, calls


def test_api_up_starts_the_client_on_the_first_probe(tmp_path):
    r, calls = run_wrapper(tmp_path, fail_first=0)
    assert r.returncode == 0, r.stderr
    assert "CLIENT-STARTED" in r.stdout
    assert calls == 1


def test_api_arriving_late_is_waited_for(tmp_path):
    """The 12-15 09:27 shape: the daemon is up, its API binds seconds later."""
    r, calls = run_wrapper(tmp_path, fail_first=2, wait_s="10")
    assert r.returncode == 0, r.stderr
    assert "CLIENT-STARTED" in r.stdout
    assert calls == 3


def test_api_never_up_refuses_loud_after_the_budget(tmp_path):
    r, _ = run_wrapper(tmp_path, fail_first=10_000, wait_s="2")
    assert r.returncode == 87, r.stderr
    assert "CLIENT-STARTED" not in r.stdout
    assert "meshanchor-daemon" in r.stderr     # says what to check
    assert "2s" in r.stderr                    # says how long it waited


def test_default_budget_outlasts_what_restart_tolerates_before_parking():
    """A budget shorter than RestartSec x StartLimitBurst would let the unit
    park itself on a slow daemon instead of waiting it out."""
    m = re.search(r'MESHANCHOR_CHAT_API_WAIT_S:-(\d+)', WRAPPER.read_text())
    assert m, "wrapper lost its default API wait budget"
    unit = UNIT.read_text()
    restart_s = int(re.search(r'^RestartSec=(\d+)', unit, re.M).group(1))
    burst = int(re.search(r'^StartLimitBurst=(\d+)', unit, re.M).group(1))
    assert int(m.group(1)) > restart_s * burst


def test_a_daemon_that_is_really_down_still_parks_the_unit():
    """The other edge: the wait runs AFTER systemd counts the start (tmux
    forks at once), so each failed cycle costs budget + RestartSec. Too long
    a budget and fewer than StartLimitBurst starts ever fit the interval —
    the unit retries forever instead of failing once, clearly."""
    budget = int(re.search(r'MESHANCHOR_CHAT_API_WAIT_S:-(\d+)',
                           WRAPPER.read_text()).group(1))
    unit = UNIT.read_text()
    restart_s = int(re.search(r'^RestartSec=(\d+)', unit, re.M).group(1))
    burst = int(re.search(r'^StartLimitBurst=(\d+)', unit, re.M).group(1))
    interval = int(re.search(r'^StartLimitIntervalSec=(\d+)', unit,
                             re.M).group(1))
    # + curl's own -m 5: a listener that accepts and never answers makes one
    # cycle budget + 5 + RestartSec (review r1, measured 11.03 s at budget 6)
    assert (budget + 5 + restart_s) * burst < interval


def test_unit_stop_tolerates_an_already_gone_session():
    """When the wrapper exits, tmux's server goes with it; a strict ExecStop
    then fails ("no server running") and turns a clean exit into a unit
    failure on top of it (09:27:37.2)."""
    stops = re.findall(r'^ExecStop=(.*)$', UNIT.read_text(), re.M)
    assert stops and all(s.startswith("-") for s in stops), stops


def test_unit_does_not_claim_an_ordering_it_cannot_have():
    """After= a SYSTEM unit from a USER unit is a no-op; keeping it reads as a
    guarantee. The wrapper's wait is the ordering."""
    after = re.search(r'^After=(.*)$', UNIT.read_text(), re.M)
    assert after is None or "meshanchor-daemon" not in after.group(1)


# ── review r1 (Fable, by running) ───────────────────────────────────────

import pytest  # noqa: E402


@pytest.mark.parametrize("bad", ["1.5", "45s", "4 5", "abc"])
def test_a_non_integer_budget_never_skips_the_check(tmp_path, bad):
    """r1 IMPORTANT: bash arithmetic on '45s' aborted the if-block and the
    client started with no API (fail-open). Now: refused to the default and
    the wait still runs — the client starts only after the API answers."""
    r, calls = run_wrapper(tmp_path, fail_first=1, wait_s=bad)
    assert r.returncode == 0, r.stderr
    assert "CLIENT-STARTED" in r.stdout
    assert calls == 2                              # waited past the miss
    assert "not whole seconds" in r.stderr


def test_a_leading_zero_budget_is_decimal_not_octal(tmp_path):
    r, calls = run_wrapper(tmp_path, fail_first=1, wait_s="08")
    assert r.returncode == 0, r.stderr
    assert calls == 2
    assert "not whole seconds" not in r.stderr


def test_the_wait_polls_not_spins(tmp_path):
    r, calls = run_wrapper(tmp_path, fail_first=10_000, wait_s="2")
    assert r.returncode == 87
    assert calls <= 4, calls


def test_a_refusal_leaves_a_journal_witness(tmp_path):
    """stderr is the tmux pane, which dies with the wrapper."""
    r, _ = run_wrapper(tmp_path, fail_first=10_000, wait_s="1")
    assert r.returncode == 87
    assert "not reachable" in r.logged


def _run_update_refresh(tmp_path, dst_is_symlink=False, installed=True):
    """Execute update.sh's chat-wrapper refresh block itself, not its text."""
    text = (REPO_ROOT / "scripts" / "update.sh").read_text()
    start = text.index('mcc_src="$INSTALL_DIR/templates/python/'
                       'chat_client_wrapper.sh"')
    block = text[start:text.index("chown -R", start)]
    assert "restart" not in block.replace("next start", "")
    install_dir = tmp_path / "repo"
    (install_dir / "templates" / "python").mkdir(parents=True)
    (install_dir / "templates" / "python" / "chat_client_wrapper.sh"
     ).write_text("NEW\n")
    home = tmp_path / "home"
    (home / ".config" / "meshanchor").mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("ROOT-OWNED\n")
    dst = home / ".config" / "meshanchor" / "chat_client_wrapper.sh"
    if dst_is_symlink:
        dst.symlink_to(victim)
    elif installed:
        dst.write_text("OLD\n")
    user = subprocess.run(["id", "-un"], capture_output=True,
                          text=True).stdout.strip()
    script = tmp_path / "block.sh"
    script.write_text(f'INSTALL_DIR={install_dir}\nREAL_HOME={home}\n'
                      f'REAL_USER={user}\nGREEN=\nYELLOW=\nNC=\n' + block)
    subprocess.run(["bash", str(script)], capture_output=True, text=True,
                   timeout=30)
    return dst, victim


def test_a_pull_refreshes_an_installed_chat_wrapper(tmp_path):
    """r1 IMPORTANT: the fix had no deploy path — the TUI installer is the
    only other copier and the Version: line is read by nothing."""
    dst, _ = _run_update_refresh(tmp_path)
    assert dst.read_text() == "NEW\n"
    assert os.access(dst, os.X_OK)


def test_a_pull_never_installs_a_chat_wrapper_that_was_not_there(tmp_path):
    dst, _ = _run_update_refresh(tmp_path, installed=False)
    assert not dst.exists()


def test_the_chat_wrapper_refresh_never_writes_through_a_symlink(tmp_path):
    _, victim = _run_update_refresh(tmp_path, dst_is_symlink=True)
    assert victim.read_text() == "ROOT-OWNED\n"
