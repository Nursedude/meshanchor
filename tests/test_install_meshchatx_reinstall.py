"""install_meshchatx.sh --reinstall / --refresh, run whole on a pretend home.

MeshForge has the same class in tests/test_install_meshchatx.py; only the key
check is stood in for differently, because the two scripts read it differently.
"""
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parent.parent / "scripts" / "install_meshchatx.sh"


class TestReinstallAndRestart:
    """2026-12-31: over a `pip install --user` copy, --reinstall reported success
    while the old version kept running; pipx never replaces a file it did not make."""

    @staticmethod
    def _whole_script(tmp_path, *args, launcher="pip-user", pipx_ok=True, key_ok=True,
                      restart_ok=True):
        """The real script, start to end, on a pretend home."""
        home, stub, log = tmp_path / "home", tmp_path / "stub", tmp_path / "calls"
        for d in (home / ".local/bin", home / ".reticulum", stub):
            d.mkdir(parents=True, exist_ok=True)
        (home / ".reticulum/config").write_text("")  # else the script waits 30 s for it
        mcx = home / ".local/bin/meshchatx"
        venv = home / ".local/share/pipx/venvs/reticulum-meshchatx/bin"
        if launcher == "pip-user":
            mcx.write_text("# old one\n")
        elif launcher in ("own-venv", "other-pipx"):
            own = home / ("myvenv/bin" if launcher == "own-venv" else "old/pipx/venvs/meshchatx/bin")
            own.mkdir(parents=True)
            for f in ("meshchatx", "python3"):
                (own / f).write_text("# old one\n")
                (own / f).chmod(0o755)
            mcx.symlink_to(own / "meshchatx")
        elif not mcx.is_symlink():
            venv.mkdir(parents=True)
            (venv / "meshchatx").write_text("")
            mcx.symlink_to(venv / "meshchatx")
        log.write_text("")
        stubs = {
            "getent": f'echo "u:x:1:1::{home}:/bin/sh"',
            "pipx": f"""[ "$1" = install ] || exit 0
{"" if pipx_ok else "exit 1"}
mkdir -p {venv}; : >{venv}/meshchatx
[ -e {mcx} ] || ln -s {venv}/meshchatx {mcx}""",
            "systemctl": f'echo "$*" >>{log}\ncase "$*" in *restart*) exit {0 if restart_ok else 1};; esac',
            "python3": "echo 'v0|https://example.invalid/mf-test-never-written.whl'",
            # the key check greps this machine's rnsd config: answer it here
            "grep": f"""case "$*" in *rpc_key*) exit {0 if key_ok else 1};; esac
exec /usr/bin/grep "$@\"""",
            "ss": "echo 'LISTEN 127.0.0.1:8000 x'",
            "install": """# as Ubuntu 26.04's Rust install(1): no pipe over a file that is there
for last; do :; done
case " $* " in *" /dev/stdin "*) [ ! -e "$last" ] || { echo "install: No such file or directory" >&2; exit 1; };; esac
exec /usr/bin/install "$@\"""",
        }
        for name in ("curl", "sha256sum", "sudo", "loginctl", "sleep"):
            stubs[name] = "exit 0"
        for name, body in stubs.items():
            (stub / name).write_text("#!/bin/sh\n" + body + "\n")
            (stub / name).chmod(0o755)
        r = subprocess.run(
            ["bash", str(INSTALLER), *args], capture_output=True, text=True, timeout=25,
            env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(home)})
        return r, mcx, log.read_text()

    @pytest.mark.parametrize("launcher", ["pip-user", "own-venv", "other-pipx"])
    def test_a_copy_pipx_did_not_install_is_really_replaced(self, tmp_path, launcher):
        r, mcx, calls = self._whole_script(tmp_path, "--reinstall", launcher=launcher)
        assert r.returncode == 0, r.stdout + r.stderr
        assert ".local/share/pipx/venvs" in str(mcx.resolve()), "the old version is still the one that runs"
        kept = mcx.with_name("meshchatx.before-pipx")
        assert "old one" in kept.read_text() and str(kept) in r.stdout
        assert "--user restart meshchatx" in calls

    def test_a_failed_reinstall_puts_the_old_one_back(self, tmp_path):
        r, mcx, calls = self._whole_script(tmp_path, "--reinstall", pipx_ok=False)
        assert r.returncode != 0 and "old one" in mcx.read_text()
        assert "restart" not in calls
        assert not list(tmp_path.rglob("*.restart-owed"))

    def test_a_refresh_restarts_only_when_something_changed(self, tmp_path):
        _, _, first = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert "--user restart meshchatx" in first
        r, _, second = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "restart" not in second and "--user start meshchatx" in second
        # nothing differs on disk after a reinstall, but the program is a new one
        _, _, third = self._whole_script(tmp_path, "--reinstall", launcher="pipx")
        assert "--user restart meshchatx" in third

    def test_a_reinstall_that_stopped_half_way_still_restarts_next_run(self, tmp_path):
        self._whole_script(tmp_path, "--refresh", launcher="pipx")
        r, _, calls = self._whole_script(tmp_path, "--reinstall", launcher="pipx", key_ok=False)
        assert r.returncode == 3 and "restart" not in calls
        # a restart that failed is still owed
        assert self._whole_script(tmp_path, "--refresh", launcher="pipx", restart_ok=False)[0].returncode != 0
        r, _, calls = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert r.returncode == 0 and "--user restart meshchatx" in calls
        _, _, calls = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert "restart" not in calls
