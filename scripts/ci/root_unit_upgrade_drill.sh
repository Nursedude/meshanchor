#!/usr/bin/env bash
# SEC-3 on a REAL systemd: a box whose map, daemon, fleet
# collector and fleet watchdog run as root is upgraded.
#
# tests/test_unit_drop_root.py proves the logic against a stand-in systemctl.
# This proves what a stand-in cannot: groups at start, the shared
# RuntimeDirectory changing owner, the runuser ExecStartPre inside
# ProtectSystem=strict, NRestarts after a stop and start, a real rollback.
#
# It installs system units, so it runs ONLY on a throwaway CI machine.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true ]] || { echo "refusing: CI machines only" >&2; exit 2; }

OLD=642b1f34            # the last commit whose units ran as root
APP=/opt/meshanchor
ETC=/etc/systemd/system
MAP=meshanchor-map.service
DAEMON=meshanchor-daemon.service
COLL=meshanchor-fleet-collector.service
DOG=meshanchor-fleet-watchdog.service
ALL=("$MAP" "$DAEMON" "$COLL" "$DOG")
ME="$(id -un)"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DATA=("$HOME/.config/meshanchor" "$HOME/.local/share/meshanchor" "$HOME/.cache/meshanchor")

die() {
    echo "DRILL FAIL: $*" >&2
    systemctl --no-pager status "${ALL[@]}" >&2 || true
    sudo journalctl --no-pager -n 90 -u "$MAP" -u "$DAEMON" -u "$COLL" -u "$DOG" >&2 || true
    exit 1
}
runs_as() {  # unit user: active, and its main process belongs to user
    local pid
    systemctl is-active --quiet "$1" || die "$1 is not active"
    pid="$(systemctl show -p MainPID --value "$1")"
    [[ "$(ps -o user= -p "$pid" | tr -d ' ')" == "$2" ]] || die "$1 runs as $(ps -o user= -p "$pid"), wanted $2"
}
all_run_as() { local u; for u in "${ALL[@]}"; do runs_as "$u" "$1"; done; }
answers() {
    local i
    for ((i = 0; i < 30; i++)); do
        curl -fsS -o /dev/null --max-time 3 http://127.0.0.1:5002/healthz && return 0
        sleep 1
    done
    die "the map does not answer on :5002"
}
convert() {  # as update.sh does it
    sudo env MESHANCHOR_OPERATOR= bash -c '
        . "$1/scripts/lib/unit_render.sh"; shift
        ma_drop_root_units /etc/systemd/system "${MA_OPERATOR_UNITS[@]}"' _ "$APP"
}
fresh_count() {  # the map allows 3 starts in 60 s; the drill's own must not use them up
    sudo systemctl reset-failed "${ALL[@]}" 2>/dev/null || true
}
old_units() {
    local u
    sudo systemctl stop "${ALL[@]}" 2>/dev/null || true
    for u in "${ALL[@]}"; do
        git -C "$REPO" show "$OLD:scripts/$u" > "/tmp/$u"
        grep -q '^User=root' "/tmp/$u" || die "$OLD:$u is not a root unit"
        sudo bash -c '. "$1"; ma_render_unit "$2" "$3" "$4"' _ \
            "$APP/scripts/lib/unit_render.sh" "/tmp/$u" "$ETC/$u" "$ME"
    done
    sudo sed -i 's/127\.0\.0\.1:5000/127.0.0.1:5002/' "$ETC/$COLL"   # an operator's own edit
    sudo systemctl daemon-reload
    fresh_count
    sudo systemctl start "${ALL[@]}"
    sleep 8
    all_run_as root; answers
    sudo touch "${DATA[0]}/left_by_root" "${DATA[1]}/left_by_root"
    sudo chown root "${DATA[0]}/left_by_root" "${DATA[1]}/left_by_root"    # an earlier step handed them over
    [[ "$(sudo stat -c %U "${DATA[1]}/left_by_root")" == root ]] || die "no root-owned file to hand over"
}

echo "== install"
sudo mkdir -p "$APP"; sudo chown "$ME" "$APP"
cp -a "$REPO/." "$APP/"
python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q -r "$APP/requirements/core.txt" -r "$APP/requirements/mqtt.txt"

must_go_back() {  # drop-in body, what the refusal must say
    local rc=0 said
    old_units
    sudo mkdir -p "$ETC/$MAP.d"
    printf '[Service]\n%s\n' "$1" | sudo tee "$ETC/$MAP.d/drill.conf" >/dev/null
    sudo systemctl daemon-reload
    said="$(convert 2>&1)" || rc=$?
    echo "$said"
    [[ $rc -eq 2 ]] || die "wanted rc 2 (not converted), got $rc"
    [[ "$said" == *"$2"* && "$said" == *"put back as root"* ]] || die "refused for another reason"
    [[ "$said" != *"is DOWN"* ]] || die "the rollback left a service down"
    all_run_as root; answers
    sudo rm -r "$ETC/$MAP.d"
}
echo "== 1a. a map that cannot start as the operator: both go back to root"
# "did not stay up" or "keeps restarting": both are right for this one
must_go_back 'ExecStartPre=/usr/bin/test -w /etc' "NOT converted — $MAP"
echo "== 1b. a map that starts, dies after 8 s and starts again"
must_go_back "RestartSec=1
ExecStartPost=/bin/sh -c '[ -w /etc ] || (sleep 8; kill -KILL \$MAINPID) &'" "keeps restarting"

echo "== 2. the upgrade, after a crash that left a restart count"
old_units
sudo kill -KILL "$(systemctl show -p MainPID --value "$MAP")"
sleep 8
[[ "$(systemctl show -p NRestarts --value "$MAP")" -ge 1 ]] || die "the crash was not counted"
convert || die "the conversion returned $?"
all_run_as "$ME"; answers

echo "== 2b. the collector kept its own setting and writes as the operator"
[[ "$(grep -c '127.0.0.1:5002' "$ETC/$COLL")" -ge 2 ]] || die "the collector's --base-url was not kept"
rows() { python3 - "${DATA[1]}/fleet_history.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print(db.execute("SELECT count(*) FROM heartbeat WHERE uptime_s IS NOT NULL").fetchone()[0])  # read the map AND wrote
PY
}
collects() {
    local before i
    before="$(rows)"
    for ((i = 0; i < 90; i++)); do [[ "$(rows)" -gt "$before" ]] && return 0; sleep 1; done
    die "the collector wrote no new row in 90 s (still $before)"
}
collects

echo "== 2c. a map stopped on purpose stays stopped, though the fleet units want it"
old_units
sudo systemctl stop "$MAP"
systemctl cat "$COLL" | grep -q "^Wants=$MAP" || die "the collector no longer wants the map: this step proves nothing"
convert || die "the conversion returned $?"
systemctl is-active --quiet "$MAP" && die "the conversion started a map that was stopped"
for u in "$DAEMON" "$COLL" "$DOG"; do runs_as "$u" "$ME"; done
fresh_count
sudo systemctl start "$MAP"; answers

echo "== 3. the new daemon unit lands, as update.sh does next"
sudo env MESHANCHOR_OPERATOR= bash -c '. "$1/scripts/lib/unit_render.sh"
    ma_refresh_installed_units "$1/scripts" /etc/systemd/system "$2"' _ "$APP" "$DAEMON" || die "refresh"
grep -q runuser "$ETC/$DAEMON" || die "the new daemon unit did not land"
sudo bash -c '. "$1/scripts/lib/unit_render.sh"
    for u in "$2" "$3"; do ma_render_unit "$1/scripts/$u" "/etc/systemd/system/$u" "$4" || exit 1; done' \
    _ "$APP" "$COLL" "$DOG" "$ME" || die "render the shipped fleet units"
sudo sed -i 's/127\.0\.0\.1:5000/127.0.0.1:5002/' "$ETC/$COLL"
sudo systemctl daemon-reload
fresh_count
sudo systemctl restart "${ALL[@]}"
sleep 15
all_run_as "$ME"; answers
for u in "${ALL[@]}"; do
    [[ "$(systemctl show -p NRestarts --value "$u")" == 0 ]] || die "$u keeps restarting"
done
left="$(sudo find "${DATA[@]}" /run/meshanchor -user root 2>/dev/null || true)"
[[ -z "$left" ]] || die "root still owns: $left"
[[ -z "$(sudo find "$ETC" -maxdepth 1 \( -name '.*meshanchor*' -o -name '.ma_drop_root' \))" ]] || die "leftovers in $ETC"
collects        # under the shipped limits too
rc=0; convert || rc=$?
[[ $rc -eq 1 ]] || die "a second run should find nothing to do, got $rc"
denied="$(sudo journalctl --no-pager -u "$MAP" -u "$DAEMON" -u "$COLL" -u "$DOG" "_UID=$(id -u)" | grep -iE 'permission denied|read-only file system|readonly database' || true)"
[[ -z "$denied" ]] || die "refused as the operator: $denied"

echo "== 4. a fresh home: the daemon makes its own folders"
sudo systemctl stop "${ALL[@]}"
for d in "${DATA[@]}"; do mv "$d" "$d.old" || die "cannot move $d"; done
fresh_count
sudo systemctl start "${ALL[@]}"
sleep 8
all_run_as "$ME"; answers
for d in "${DATA[@]}"; do [[ "$(stat -c %U "$d")" == "$ME" ]] || die "$d belongs to $(stat -c %U "$d")"; done
echo "DRILL PASS"
