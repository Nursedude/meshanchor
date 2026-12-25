#!/usr/bin/env bash
# SEC-3 on a REAL systemd: a box whose map and daemon run as root is upgraded.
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
ME="$(id -un)"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DATA=("$HOME/.config/meshanchor" "$HOME/.local/share/meshanchor" "$HOME/.cache/meshanchor")

die() {
    echo "DRILL FAIL: $*" >&2
    systemctl --no-pager status "$MAP" "$DAEMON" >&2 || true
    sudo journalctl --no-pager -n 60 -u "$MAP" -u "$DAEMON" >&2 || true
    exit 1
}
runs_as() {  # unit user: active, and its main process belongs to user
    local pid
    systemctl is-active --quiet "$1" || die "$1 is not active"
    pid="$(systemctl show -p MainPID --value "$1")"
    [[ "$(ps -o user= -p "$pid" | tr -d ' ')" == "$2" ]] || die "$1 runs as $(ps -o user= -p "$pid"), wanted $2"
}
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
        ma_drop_root_units /etc/systemd/system "$@"' _ "$APP" "$MAP" "$DAEMON"
}
fresh_count() {  # the map allows 3 starts in 60 s; the drill's own must not use them up
    sudo systemctl reset-failed "$MAP" "$DAEMON" 2>/dev/null || true
}
old_units() {
    local u
    sudo systemctl stop "$MAP" "$DAEMON" 2>/dev/null || true
    for u in "$MAP" "$DAEMON"; do
        git -C "$REPO" show "$OLD:scripts/$u" > "/tmp/$u"
        grep -q '^User=root' "/tmp/$u" || die "$OLD:$u is not a root unit"
        sudo bash -c '. "$1"; ma_render_unit "$2" "$3" "$4"' _ \
            "$APP/scripts/lib/unit_render.sh" "/tmp/$u" "$ETC/$u" "$ME"
    done
    sudo systemctl daemon-reload
    fresh_count
    sudo systemctl start "$MAP" "$DAEMON"
    sleep 8
    runs_as "$MAP" root; runs_as "$DAEMON" root; answers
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
    runs_as "$MAP" root; runs_as "$DAEMON" root; answers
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
runs_as "$MAP" "$ME"; runs_as "$DAEMON" "$ME"; answers

echo "== 3. the new daemon unit lands, as update.sh does next"
sudo env MESHANCHOR_OPERATOR= bash -c '. "$1/scripts/lib/unit_render.sh"
    ma_refresh_installed_units "$1/scripts" /etc/systemd/system "$2"' _ "$APP" "$DAEMON" || die "refresh"
grep -q runuser "$ETC/$DAEMON" || die "the new daemon unit did not land"
sudo systemctl daemon-reload
fresh_count
sudo systemctl restart "$DAEMON" "$MAP"
sleep 15
runs_as "$MAP" "$ME"; runs_as "$DAEMON" "$ME"; answers
for u in "$MAP" "$DAEMON"; do
    [[ "$(systemctl show -p NRestarts --value "$u")" == 0 ]] || die "$u keeps restarting"
done
left="$(sudo find "${DATA[@]}" /run/meshanchor -user root 2>/dev/null || true)"
[[ -z "$left" ]] || die "root still owns: $left"
[[ -z "$(sudo find "$ETC" -maxdepth 1 \( -name '.*meshanchor*' -o -name '.ma_drop_root' \))" ]] || die "leftovers in $ETC"
rc=0; convert || rc=$?
[[ $rc -eq 1 ]] || die "a second run should find nothing to do, got $rc"
denied="$(sudo journalctl --no-pager -u "$MAP" -u "$DAEMON" "_UID=$(id -u)" | grep -iE 'permission denied|read-only file system' || true)"
[[ -z "$denied" ]] || die "refused as the operator: $denied"

echo "== 4. a fresh home: the daemon makes its own folders"
sudo systemctl stop "$DAEMON" "$MAP"
for d in "${DATA[@]}"; do mv "$d" "$d.old" || die "cannot move $d"; done
fresh_count
sudo systemctl start "$DAEMON" "$MAP"
sleep 8
runs_as "$MAP" "$ME"; runs_as "$DAEMON" "$ME"; answers
for d in "${DATA[@]}"; do [[ "$(stat -c %U "$d")" == "$ME" ]] || die "$d belongs to $(stat -c %U "$d")"; done
echo "DRILL PASS"
