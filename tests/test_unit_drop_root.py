"""SEC-3: the map, the daemon and the fleet units run as the operator, never root.

The map listens on the LAN and was shipped ``User=root``. The shipped units now
carry the operator placeholder, and ``ma_drop_root_units`` converts a box that
still runs the old ones. Run here for real against a scratch unit dir, with a
``systemctl`` that keeps state and can be told to fail.
"""
import os
import pwd
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts" / "lib" / "unit_render.sh"
ME = pwd.getpwuid(os.getuid()).pw_name
MAP, DAEMON = "meshanchor-map.service", "meshanchor-daemon.service"
COLL, DOG = "meshanchor-fleet-collector.service", "meshanchor-fleet-watchdog.service"
OLD = "[Unit]\nDescription=x\n\n[Service]\nType=simple\nUser=root\nExecStart=/bin/x --port 5000\n{pin}"
PIN = f"Environment=SUDO_USER={ME}\n"

#: units that need root, and why
ROOT_ON_PURPOSE = {
    "meshanchor.service",                   # starts/stops rnsd and meshtasticd (SECURITY.md)
    "meshanchor-daemon-restart.service",    # one `systemctl restart`, from a timer
    "meshanchor-map-restart.service",       # the same, for the map
    # NOT YET converted, a known gap (SECURITY.md): the radio service itself
    "meshtasticd-native.service", "meshtasticd-alt.service",
}

pytestmark = pytest.mark.skipif(ME == "root", reason="the operator cannot be root")

SHIM = r'''#!/bin/bash
S="$SHIM_STATE"; echo "$*" >> "$S/calls"
case "$1" in
  is-active) [[ -e "$S/active.${@: -1}" ]] ;;
  stop) shift; [[ -e "$S/fail_stop" ]] && exit 1; for u; do rm -f "$S/active.$u"; done ;;
  reset-failed) shift; for u; do rm -f "$S/starts.$u"; done ;;
  start) shift; only=; [[ "$1" != --job-mode=ignore-dependencies ]] || { only=1; shift; }
      for u; do
      # systemd's start limit: 3 until reset-failed; a dying unit uses them up
      # on its automatic restarts
      n=$(cat "$S/starts.$u" 2>/dev/null || echo 0)
      if [[ $n -ge 3 || -e "$S/stuck.$u" ]]; then exit 1; fi
      echo $((n + 1)) > "$S/starts.$u"
      # "dies as the operator": up as root, down once converted
      if [[ -e "$S/dies.$u" ]] && ! grep -q '^User=root' "$UNITS/$u"; then
        echo 3 > "$S/starts.$u"; continue; fi
      # Wants=: starting this unit starts another one too
      w="$u"; while [[ -z "$only" && -e "$S/wants.$w" ]]; do
        w="$(cat "$S/wants.$w")"; : > "$S/active.$w"; done
      : > "$S/active.$u"; done ;;
  daemon-reload) ;;
  show) if [[ -e "$S/loops.${@: -1}" ]] && ! grep -q '^User=root' "$UNITS/${@: -1}"; then echo 3; else echo 0; fi ;;
esac
'''


@pytest.fixture
def box(tmp_path):
    class Box:
        units, state, bindir = tmp_path / "units", tmp_path / "state", tmp_path / "bin"

        def write(self, name, pin=PIN):
            (self.units / name).write_text(OLD.format(pin=pin))

        def up(self, *names):
            for n in names:
                (self.state / f"active.{n}").touch()

        def active(self):
            return sorted(p.name[7:] for p in self.state.glob("active.*"))

        def calls(self):
            f = self.state / "calls"
            return f.read_text().splitlines() if f.exists() else []

        def run(self, *names, **env):
            e = {**os.environ, "PATH": f"{self.bindir}:{os.environ['PATH']}",
                 "SHIM_STATE": str(self.state), "UNITS": str(self.units),
                 "MA_DROP_ROOT_SETTLE": "0", "MA_CLAIM_FROM": "nobody",
                 "MESHANCHOR_OPERATOR": "", **env}
            return subprocess.run(
                ["bash", "-c", '. "$1"; d="$2"; shift 2; ma_drop_root_units "$d" "$@"',
                 "_", str(LIB), str(self.units), *(names or (MAP, DAEMON))],
                env=e, capture_output=True, text=True, timeout=30)
    b = Box()
    for d in (b.units, b.state, b.bindir):
        d.mkdir()
    (b.bindir / "systemctl").write_text(SHIM)
    (b.bindir / "systemctl").chmod(0o755)
    # The real one would change this machine's groups.
    (b.bindir / "usermod").write_text('#!/bin/bash\necho "usermod $*" >> "$SHIM_STATE/calls"\n')
    (b.bindir / "usermod").chmod(0o755)
    return b


def _user(box, name):
    return re.findall(r"^User=(.*)$", (box.units / name).read_text(), re.M)


def test_shipped_operator_units_never_run_as_root():
    for unit in (MAP, DAEMON, COLL, DOG):
        body = (REPO / "scripts" / unit).read_text()
        assert re.findall(r"^User=(.*)$", body, re.M) == ["__MESHANCHOR_USER__"], unit
        assert re.findall(r"^Group=(.*)$", body, re.M) == ["__MESHANCHOR_GROUP__"], unit


def test_the_shipped_map_unit_says_which_address_it_listens_on():
    body = (REPO / "scripts" / MAP).read_text()
    assert body.count("--daemon") == body.count("--daemon --host 0.0.0.0 ") == 2
    assert "listens on **every interface**" in (REPO / "SECURITY.md").read_text()


def test_the_daemon_never_makes_root_owned_folders_in_the_operators_home():
    for line in (REPO / "scripts" / DAEMON).read_text().splitlines():
        if line.startswith("ExecStartPre=+"):
            assert line.startswith("ExecStartPre=+/usr/sbin/runuser -u __MESHANCHOR_USER__ -- "), line


def test_the_fleet_units_cannot_gain_rights():
    for unit in (COLL, DOG):
        body = (REPO / "scripts" / unit).read_text()
        assert "\nNoNewPrivileges=true\n" in body and "\nProtectSystem=full\n" in body, unit


def test_every_shipped_root_unit_is_a_named_exception():
    """A new unit that runs as root has to be argued for here."""
    root = {p.name for p in [*(REPO / "scripts").glob("*.service"),
                             *(REPO / "templates" / "systemd").glob("*.service")]
            if "-user" not in p.name
            and set(re.findall(r"^User=(.*)$", p.read_text(), re.M)) <= {"root"}}
    assert root == ROOT_ON_PURPOSE


def test_the_one_list_is_what_every_installer_converts():
    out = subprocess.run(["bash", "-c", '. "$1"; printf "%s\\n" "${MA_OPERATOR_UNITS[@]}"', "_", str(LIB)],
                         capture_output=True, text=True, timeout=30).stdout.split()
    assert out == [MAP, DAEMON, COLL, DOG]
    for script in ("update.sh", "install_noc.sh", "deploy_noc.sh"):
        calls = [ln for ln in (REPO / "scripts" / script).read_text().splitlines()
                 if "ma_drop_root_units " in ln.split("#")[0]]
        assert calls and all('"${MA_OPERATOR_UNITS[@]}"' in ln for ln in calls), script


def test_the_installer_has_no_second_copy_of_either_unit():
    body = (REPO / "scripts" / "install_noc.sh").read_text()
    for unit in (MAP, DAEMON):
        assert f"cat > /etc/systemd/system/{unit}" not in body


@pytest.mark.parametrize("script,writer", [
    ("update.sh", "if ma_refresh_installed_units"),
    ("install_noc.sh", "ma_render_unit "),
    ("deploy_noc.sh", "ma_render_unit "),
])
def test_every_writer_converts_before_it_writes(script, writer):
    """A new unit over root-owned files starts and then cannot write."""
    lines = [ln.split("#")[0] for ln in (REPO / "scripts" / script).read_text().splitlines()]
    convert = [i for i, ln in enumerate(lines) if "ma_drop_root_units " in ln]
    write = [i for i, ln in enumerate(lines) if writer in ln]
    assert convert and write and convert[0] < write[0], (convert, write)


def test_converts_both_and_restarts_only_what_ran(box):
    box.write(MAP), box.write(DAEMON)
    box.up(DAEMON)
    r = box.run()
    assert r.returncode == 0, r.stderr
    assert _user(box, MAP) == _user(box, DAEMON) == [ME]
    assert box.active() == [DAEMON]                       # the stopped map stays stopped
    assert "--port 5000" in (box.units / MAP).read_text()     # the rest is untouched
    assert not list(box.units.glob(".*root"))


def test_the_fleet_units_convert_and_keep_the_operators_own_settings(box):
    """The live shape: map and daemon converted earlier, the fleet units not."""
    for n in (MAP, DAEMON):
        box.write(n)
        (box.units / n).write_text(OLD.format(pin=PIN).replace("User=root", f"User={ME}"))
    box.write(COLL), box.write(DOG)
    box.up(MAP, DAEMON, COLL, DOG)
    r = box.run(MAP, DAEMON, COLL, DOG)
    assert r.returncode == 0, r.stderr
    assert _user(box, COLL) == _user(box, DOG) == [ME]
    assert "--port 5000" in (box.units / COLL).read_text()
    assert box.active() == sorted([MAP, DAEMON, COLL, DOG])
    assert f"now run as {ME}, not root: {COLL} {DOG}" in r.stdout


@pytest.mark.parametrize("dies", [False, True])
def test_a_map_stopped_on_purpose_is_not_started_by_the_fleet_units(box, dies):
    """They say Wants=meshanchor-map: their start pulls it up (success and
    rollback alike)."""
    for n in (MAP, COLL):
        box.write(n)
    box.up(COLL)
    (box.state / f"wants.{COLL}").write_text(MAP)
    (box.state / f"wants.{MAP}").write_text("meshtasticd.service")     # and so on
    if dies:
        (box.state / f"dies.{COLL}").touch()
    r = box.run(MAP, DAEMON, COLL, DOG)
    assert r.returncode == (2 if dies else 0), r.stderr
    assert box.active() == [COLL]


def test_a_service_that_is_not_ours_to_stop_is_never_stopped(box):
    """Fable r1: a record left by an older converter names the map and daemon
    only; the running fleet units were then taken for "stopped on purpose"."""
    for n in (MAP, DAEMON, COLL, DOG):
        box.write(n)
    box.up(COLL, DOG)
    (box.units / ".ma_drop_root").write_text(f"{MAP}\n{DAEMON}\n")
    r = box.run(MAP, DAEMON, COLL, DOG)
    assert r.returncode == 0, r.stderr
    assert box.active() == sorted([MAP, DAEMON, COLL, DOG])


def test_a_recovery_that_cannot_start_a_service_says_it_is_down(box):
    box.write(MAP)
    (box.state / f"stuck.{MAP}").touch()
    (box.units / ".ma_drop_root").write_text(f"{MAP}\n")
    assert f"{MAP} is DOWN and was running" in box.run().stderr


@pytest.mark.parametrize("rc,daemon_user,refreshed", [
    (0, ME, True), (1, ME, True), (2, "root", False),
    (2, ME, True),              # only a fleet unit failed: the daemon's is safe
])
def test_update_refreshes_the_daemon_unless_it_is_still_root(tmp_path, rc, daemon_user, refreshed):
    text = (REPO / "scripts" / "update.sh").read_text()
    i = text.index("_MA_REFRESH_UNITS=(meshanchor-daemon.service"); j = text.index("\nif ma_refresh_installed_units", i)
    block = "\n".join(ln for ln in text[i:j].splitlines() if not ln.startswith(". "))
    out = subprocess.run(
        ["bash", "-euc", f"MA_OPERATOR_UNITS=(x); ma_drop_root_units() {{ return {rc}; }}; "
         f"_ma_unit_user() {{ echo {daemon_user}; }}\n{block}\necho \"${{_MA_REFRESH_UNITS[@]}}\""],
        capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert (DAEMON in out.stdout.split()) is refreshed and "meshanchor.service" in out.stdout.split()


def test_nothing_to_do_touches_nothing(box):
    box.write(MAP)
    (box.units / MAP).write_text(OLD.format(pin=PIN).replace("User=root", f"User={ME}"))
    box.up(MAP)
    assert box.run().returncode == 1
    assert box.calls() == []


def test_a_drop_in_that_already_names_the_operator_counts(box):
    """meshanchor-server: root in the unit, the operator in a drop-in."""
    box.write(MAP)
    (box.units / f"{MAP}.d").mkdir()
    (box.units / f"{MAP}.d" / "user.conf").write_text(f"[Service]\nUser={ME}\n")
    assert box.run().returncode == 1
    assert _user(box, MAP) == ["root"] and box.calls() == []


def test_no_user_line_is_root(box):
    box.write(MAP)
    (box.units / MAP).write_text(OLD.format(pin=PIN).replace("User=root\n", ""))
    assert box.run().returncode == 0
    assert _user(box, MAP) == [ME]


def test_a_unit_that_does_not_stay_up_puts_everything_back(box):
    box.write(MAP), box.write(DAEMON)
    before = (box.units / MAP).read_text()
    box.up(MAP, DAEMON)
    (box.state / f"dies.{MAP}").touch()
    r = box.run()
    assert r.returncode == 2 and "NOT converted" in r.stderr and MAP in r.stderr
    assert (box.units / MAP).read_text() == (box.units / DAEMON).read_text() == before
    assert box.active() == [DAEMON, MAP]                  # both running again, as before


def test_a_rollback_that_cannot_start_a_service_says_it_is_down(box):
    """Review r3: "put back as root" was printed whatever the start said."""
    box.write(MAP), box.up(MAP)
    (box.state / f"stuck.{MAP}").touch()
    r = box.run()
    assert r.returncode == 2 and f"{MAP} is DOWN" in r.stderr


def test_a_drop_in_that_forces_root_is_put_back_not_half_done(box):
    box.write(MAP)
    (box.units / f"{MAP}.d").mkdir()
    (box.units / f"{MAP}.d" / "z.conf").write_text("[Service]\nUser=root\n")
    box.up(MAP)
    assert box.run().returncode == 2
    assert _user(box, MAP) == ["root"] and box.active() == [MAP]


def test_a_unit_without_a_pin_is_refused_untouched(box):
    """Its data lives under /root: converted, it would start empty."""
    box.write(MAP, pin="")
    box.up(MAP)
    r = box.run(SUDO_USER=ME)
    assert r.returncode == 2 and "/root" in r.stderr
    assert _user(box, MAP) == ["root"] and box.calls() == []
    # ... and what the message says to do next works (review r1: a dead end).
    assert f"MESHANCHOR_OPERATOR={ME}" in r.stderr
    assert box.run(MESHANCHOR_OPERATOR=ME).returncode == 0
    assert _user(box, MAP) == [ME] and box.active() == [MAP]
    assert f"Environment=SUDO_USER={ME}" in (box.units / MAP).read_text()


def test_a_unit_in_a_restart_loop_is_not_converted(box):
    box.write(MAP), box.up(MAP)
    (box.state / f"loops.{MAP}").touch()
    r = box.run()
    assert r.returncode == 2 and "keeps restarting" in r.stderr
    assert _user(box, MAP) == ["root"] and box.active() == [MAP]


def _claim_shim(box, body):
    home = box.units.parent / "home"
    (home / ".config" / "meshanchor").mkdir(parents=True)
    (home / ".config" / "meshanchor" / "f").touch()
    (box.bindir / "chown").write_text("#!/bin/bash\n" + body)
    (box.bindir / "getent").write_text(
        f'#!/bin/bash\n[[ "$1" == passwd ]] && echo "{ME}:x:1:1::{home}:/bin/sh"\nexit 0\n')
    for n in ("chown", "getent"):
        (box.bindir / n).chmod(0o755)


@pytest.mark.parametrize("sig", ["HUP", "TERM", "INT"])
def test_a_dropped_session_does_not_leave_the_services_down(box, sig):
    """Review r1: a signal during the ownership walk left both stopped."""
    box.write(MAP), box.write(DAEMON), box.up(MAP, DAEMON)
    _claim_shim(box, f'kill -{sig} "$(cat "$SHIM_STATE/pid")"\n')
    r = subprocess.run(
        ["bash", "-c", 'echo $$ > "$SHIM_STATE/pid"; . "$1"; ma_drop_root_units "$2" "$3" "$4"',
         "_", str(LIB), str(box.units), MAP, DAEMON],
        env={**os.environ, "PATH": f"{box.bindir}:{os.environ['PATH']}", "UNITS": str(box.units),
             "SHIM_STATE": str(box.state), "MA_DROP_ROOT_SETTLE": "0", "MA_CLAIM_FROM": ME,
             "MESHANCHOR_OPERATOR": ""}, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert box.active() == [DAEMON, MAP] and _user(box, MAP) == [ME]


def test_linked_data_is_refused_before_anything_stops_and_says_the_way_out(box):
    """Review r2: refused only after the stop, so every update bounced both."""
    box.write(MAP), box.write(DAEMON), box.up(MAP, DAEMON)
    _claim_shim(box, "exit 0\n")
    home, ssd = box.units.parent / "home", box.units.parent / "ssd"
    (home / ".config" / "meshanchor").rename(ssd)
    (home / ".config" / "meshanchor").symlink_to(ssd)
    r = box.run(MA_CLAIM_FROM=ME)
    assert r.returncode == 2 and "chown -R" in r.stderr and str(ssd) in r.stderr
    assert not any(c.startswith(("stop", "start")) for c in box.calls()), box.calls()
    assert _user(box, MAP) == ["root"] and box.active() == [DAEMON, MAP]
    # the way out: once root owns nothing in there, the link is no obstacle
    assert box.run(MA_CLAIM_FROM="nobody").returncode == 0
    assert _user(box, MAP) == [ME]


def test_a_killed_run_is_picked_up_by_the_next_one(box):
    box.write(MAP), box.write(DAEMON), box.up(MAP)
    (box.state / f"wants.{MAP}").write_text(DAEMON)        # must not come up with it
    _claim_shim(box, 'kill -KILL "$(cat "$SHIM_STATE/pid")"\n')
    env = {**os.environ, "PATH": f"{box.bindir}:{os.environ['PATH']}", "UNITS": str(box.units),
           "SHIM_STATE": str(box.state), "MA_DROP_ROOT_SETTLE": "0", "MA_CLAIM_FROM": ME,
           "MESHANCHOR_OPERATOR": ""}
    subprocess.run(["bash", "-c", 'echo $$ > "$SHIM_STATE/pid"; . "$1"; ma_drop_root_units "$2" "$3" "$4"',
                    "_", str(LIB), str(box.units), MAP, DAEMON], env=env, timeout=30)
    assert box.active() == []                              # killed while down
    (box.bindir / "chown").write_text("#!/bin/bash\n")
    r = box.run()
    assert r.returncode == 0 and "cut off" in r.stderr
    assert box.active() == [MAP]                           # what ran before, only
    assert _user(box, MAP) == _user(box, DAEMON) == [ME]
    assert not list(box.units.glob(".*"))


def test_a_failed_stop_changes_nothing(box):
    box.write(MAP)
    box.up(MAP)
    (box.state / "fail_stop").touch()
    assert box.run().returncode == 2
    assert _user(box, MAP) == ["root"] and box.active() == [MAP]


def test_claim_hands_over_files_but_never_follows_a_link(tmp_path):
    """chown is recorded, not run: only root can really give files away."""
    home, bindir = tmp_path / "home", tmp_path / "bin"
    data = home / ".config" / "meshanchor"
    (data / "sub").mkdir(parents=True)
    (data / "sub" / "a.db").touch()
    (data / "link").symlink_to("/etc/hostname")
    (home / ".cache").mkdir()
    outside = tmp_path / "outside"                 # stands in for /etc
    (outside / "meshanchor").mkdir(parents=True)
    (outside / "meshanchor" / "trusted_networks").touch()
    (home / ".local").symlink_to(outside)          # review r1: a linked PARENT
    (outside / "share").symlink_to(outside)
    (home / ".cache" / "meshanchor").symlink_to(outside / "meshanchor")
    bindir.mkdir()
    (bindir / "chown").write_text('#!/bin/bash\necho "$PWD $*" >> "$OUT"\n')
    (bindir / "getent").write_text(f'#!/bin/bash\necho "{ME}:x:1:1::{home}:/bin/sh"\n')
    for f in bindir.iterdir():
        f.chmod(0o755)
    out = tmp_path / "out"
    r = subprocess.run(["bash", "-c", '. "$1"; ma_claim_operator_data "$2"',
                        "_", str(LIB), ME],
                       env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                            "OUT": str(out), "MA_CLAIM_FROM": ME},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and r.stderr.count("through a link") == 2, r.stderr
    said = out.read_text()
    assert "a.db" in said and "-h " in said
    lines = said.splitlines()                      # the parents, themselves only
    for parent in ("./.config", "./.cache"):
        assert any(ln.startswith(f"{home} -h ") and ln.endswith(f" {parent}") for ln in lines), said
    assert "./link" not in said and "outside" not in said
