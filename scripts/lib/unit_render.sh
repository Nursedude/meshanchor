#!/usr/bin/env bash
# Render a shipped systemd unit for THIS host's operator (#151 item 1).
#
# Shipped units carried the developer's login (SUDO_USER=, User=, /home/<login>)
# and were cp'd verbatim, so on any other host the daemon read config from a
# home that does not exist there while the TUI used the real one — silently.
# Units now carry placeholders, filled here:
#   __MESHANCHOR_USER__  the operator login
#   __MESHANCHOR_HOME__  that login's home, from getent (not assumed /home/<u>)
#   __MESHANCHOR_GROUP__ that login's primary group (not assumed == login)
#
# Operator resolution (ma_resolve_unit_user), first hit wins:
#   1. $MESHANCHOR_OPERATOR            explicit override
#   2. the INSTALLED unit's SUDO_USER pin, only if that user EXISTS here — a
#      deploy keeps the box's user, but an old unit carrying a login from
#      another host (the #151 box) is not carried forward
#   3. $SUDO_USER, then $USER, then the real uid
# root and unknown users are refused. A render never leaves a placeholder in
# the destination; a refused render leaves the destination untouched.
#
# Sourced by install_noc.sh / update.sh / deploy_noc.sh. For units no
# installer handles (meshcore-radio, fleet-collector, fleet-watchdog):
#   sudo bash scripts/lib/unit_render.sh scripts/<unit>.service [dest-dir]

# The system services that run as the operator, never root (SEC-3). ONE list:
# update.sh, install_noc.sh and deploy_noc.sh all convert exactly these. They
# share folders, so they convert together. NOT here: meshanchor.service (the
# orchestrator) starts and stops rnsd/meshtasticd and writes under /etc.
# shellcheck disable=SC2034  # used by the scripts that source this file
MA_OPERATOR_UNITS=(meshanchor-map.service meshanchor-daemon.service
                   meshanchor-fleet-collector.service meshanchor-fleet-watchdog.service)

_ma_valid_login() {
    # shadow useradd's charset; getent is the existence check. Excludes the
    # sed-unsafe set (| & \ whitespace).
    [[ -n "$1" && "$1" != "root" && "$1" =~ ^[a-zA-Z0-9_.][a-zA-Z0-9_.-]*\$?$ ]] \
        && getent passwd "$1" >/dev/null 2>&1 \
        && [[ "$(id -u "$1" 2>/dev/null || echo 0)" != 0 ]]   # root by another name
}

ma_resolve_unit_user() {
    local installed="${1:-}" pin u
    if [[ -n "${MESHANCHOR_OPERATOR:-}" ]]; then
        _ma_valid_login "$MESHANCHOR_OPERATOR" && { echo "$MESHANCHOR_OPERATOR"; return 0; }
        echo "unit_render: MESHANCHOR_OPERATOR='$MESHANCHOR_OPERATOR' is root or not a user here" >&2
        return 1
    fi
    if [[ -n "$installed" && -f "$installed" ]]; then
        pin="$(sed -n 's/^Environment=SUDO_USER=\([^[:space:]]*\).*/\1/p' "$installed" | tail -1)"
        if _ma_valid_login "$pin"; then echo "$pin"; return 0; fi
        [[ -n "$pin" ]] && echo "unit_render: ignoring installed pin SUDO_USER='$pin' (not a user on this host)" >&2
    fi
    for u in "${SUDO_USER:-}" "${USER:-}" "$(id -un 2>/dev/null)"; do
        _ma_valid_login "$u" && { echo "$u"; return 0; }
    done
    echo "unit_render: no operator login resolved (SUDO_USER='${SUDO_USER:-}' USER='${USER:-}'); set MESHANCHOR_OPERATOR=<user>" >&2
    return 1
}

ma_render_unit() {
    local src="$1" dst="$2" user="$3" home group home_esc tmp
    if ! _ma_valid_login "$user"; then
        echo "unit_render: refusing '$user' for $(basename "$dst") (root, empty or not a user here)" >&2
        return 1
    fi
    home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -n "$home" ]] || { echo "unit_render: no home for '$user'" >&2; return 1; }
    group="$(id -gn "$user" 2>/dev/null)"
    [[ -n "$group" ]] || { echo "unit_render: no primary group for '$user'" >&2; return 1; }
    home_esc="$(printf '%s' "$home" | sed 's/[&|\\]/\\&/g')"
    tmp="$(mktemp "$(dirname "$dst")/.unit_render.XXXXXX")" || return 1
    if ! sed -e "s|__MESHANCHOR_USER__|$user|g" -e "s|__MESHANCHOR_HOME__|$home_esc|g" \
             -e "s|__MESHANCHOR_GROUP__|$group|g" "$src" > "$tmp"; then
        rm -f "$tmp"; return 1
    fi
    if grep -q "__MESHANCHOR_" "$tmp"; then
        echo "unit_render: $(basename "$src") has an unknown placeholder: $(grep -o '__MESHANCHOR_[A-Z_]*__' "$tmp" | sort -u | tr '\n' ' ')" >&2
        rm -f "$tmp"; return 1
    fi
    chmod 0644 "$tmp" && mv -f "$tmp" "$dst"
}

# Refresh each unit ALREADY installed in <dst-dir> from <src-dir> — never
# installs a new one (a deploy must not change WHICH services run). Placeholder
# units render for this host's operator; a refused render keeps the installed
# unit, loudly. Returns 0 if any unit was updated, 1 if none.
#   ma_refresh_installed_units <src-dir> <dst-dir> <unit>...
ma_refresh_installed_units() {
    local src_dir="$1" dst_dir="$2" unit u updated=1
    shift 2
    for unit in "$@"; do
        [[ -f "$dst_dir/$unit" && -f "$src_dir/$unit" ]] || continue
        # Never replace a unit that runs a DIFFERENT PROGRAM under the same
        # name (2026-10-21: the TUI launcher's unit overwrote the running NOC
        # orchestrator's meshanchor.service; the next restart crash-looped it
        # 2,172 times). utils.user_unit_templates is the one rule.
        local sp_out sp_rc=0
        sp_out="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(dirname "${BASH_SOURCE[0]}")/../../src" timeout 30 python3 -m utils.user_unit_templates same-program "$dst_dir/$unit" "$src_dir/$unit" 2>/dev/null)" || sp_rc=$?
        if [[ $sp_rc -ne 0 ]]; then
            echo -e "  ${YELLOW:-}⚠ $unit NOT replaced — installed vs template: ${sp_out:-same-program check could not run (rc=$sp_rc)}; decide which program owns the name, then install it by hand${NC:-}"
            continue
        fi
        if grep -q "__MESHANCHOR_" "$src_dir/$unit"; then
            if u="$(ma_resolve_unit_user "$dst_dir/$unit")" \
                    && ma_render_unit "$src_dir/$unit" "$dst_dir/$unit" "$u"; then
                echo -e "  ${GREEN:-}✓ $unit updated (operator: $u)${NC:-}"
                updated=0
            else
                echo -e "  ${YELLOW:-}⚠ $unit NOT updated — no operator resolved; installed unit kept. Set MESHANCHOR_OPERATOR=<user> and re-run${NC:-}"
            fi
        else
            cp "$src_dir/$unit" "$dst_dir/$unit"
            echo -e "  ${GREEN:-}✓ $unit updated${NC:-}"
            updated=0
        fi
    done
    return "$updated"
}

# True if an INSTALLED unit is in a #151-broken shape: a leftover placeholder,
# or a SUDO_USER pin naming a login that does not exist on this host.
ma_unit_is_broken() {
    local installed="$1" pin
    grep -q "__MESHANCHOR_" "$installed" && return 0
    pin="$(sed -n 's/^Environment=SUDO_USER=\([^[:space:]]*\).*/\1/p' "$installed" | tail -1)"
    [[ -n "$pin" ]] && ! _ma_valid_login "$pin"
}

# Like ma_refresh_installed_units, but only for units in a broken shape. For
# units whose shipped file differs from a working install on purpose (the map:
# shipped on the coexist :5002, meshanchor-server serves :5000) — a blanket
# refresh would move a live service. Returns 0 if any unit was repaired.
#   ma_repair_installed_units <src-dir> <dst-dir> <unit>...
ma_repair_installed_units() {
    local src_dir="$1" dst_dir="$2" unit broken=()
    shift 2
    for unit in "$@"; do
        [[ -f "$dst_dir/$unit" ]] && ma_unit_is_broken "$dst_dir/$unit" && broken+=("$unit")
    done
    [[ ${#broken[@]} -gt 0 ]] || return 1
    ma_refresh_installed_units "$src_dir" "$dst_dir" "${broken[@]}"
}

# Hand the operator what a root-run MeshAnchor service left in their home, so
# the same service can run as them. Root does this inside folders the operator
# controls, so a link must never aim it elsewhere: enter the folder first, then
# check where we really are, and work from inside (-execdir). Only root-owned
# entries, never a symlink. A folder reached through a link (data moved to
# another disk) is left to a human, unless root owns nothing in it.
#   ma_claim_operator_data <user> [check]    check: report, change nothing
ma_claim_operator_data() {
    local user="$1" mode="${2:-}" home real group d name parent rc=0
    _ma_valid_login "$user" || return 1
    home="$(getent passwd "$user" | cut -d: -f6)"
    group="$(id -gn "$user" 2>/dev/null)"
    [[ -n "$home" && -n "$group" ]] || return 1
    real="$(cd "$home" 2>/dev/null && pwd -P)" || return 1
    for d in .config/meshanchor .local/share/meshanchor .cache/meshanchor; do
        [[ -d "$home/$d" ]] || continue
        (
            cd "$home/$d" || exit 1
            if [[ "$(pwd -P)" != "$real/$d" ]]; then
                [[ -n "$(find . -xdev -user "${MA_CLAIM_FROM:-root}" ! -type l -print -quit)" ]] || exit 0
                echo "unit_render: $home/$d is reached through a link, and root owns files in $(pwd -P). If that is your MeshAnchor data: sudo systemctl stop meshanchor-map meshanchor-daemon meshanchor-fleet-collector meshanchor-fleet-watchdog; sudo chown -R $user:$group $(printf '%q' "$(pwd -P)"); run this again; then start the ones you use" >&2
                exit 1
            fi
            [[ "$mode" != check ]] || exit 0
            find . -xdev -user "${MA_CLAIM_FROM:-root}" ! -type l -execdir chown -h "$user:$group" {} +
        ) || rc=1
    done
    [[ "$mode" != check ]] || return "$rc"
    # The folders above them, when root's `mkdir -p` made those too: the folder
    # itself, never what else is in it, and never through a link.
    for name in .config .cache .local .local/share; do
        parent="$real/$name"; parent="${parent%/*}"; name="${name##*/}"
        [[ -d "$parent/$name" && ! -L "$parent/$name" ]] || continue
        (
            cd "$parent" && [[ "$(pwd -P)" == "$parent" ]] || exit 0
            find "./$name" -maxdepth 0 -type d -user "${MA_CLAIM_FROM:-root}" -execdir chown -h "$user:$group" {} +
        ) || rc=1
    done
    return "$rc"
}

# The User= an installed unit really runs as: the last one wins, drop-ins after
# the unit, in name order (systemd's rule). Empty means root.
_ma_unit_user() {
    local f u="" line
    for f in "$1" "$1".d/*.conf; do
        [[ -f "$f" ]] || continue
        while IFS= read -r line; do u="${line#User=}"; done < <(grep '^User=' "$f")
    done
    echo "${u:-root}"
}

# Start units, forgetting earlier starts first: the map allows 3 in 60 s, so a
# map that died quickly could have its ROLLBACK start refused (review r3).
# ONLY the units named: the fleet units say Wants=meshanchor-map and the map
# says Wants=meshtasticd, so a plain start would also start one somebody had
# stopped on purpose, and an upgrade must never change WHICH services run.
# (Ignoring the order is safe: this runs on a booted box, and each of these
# services copes with another one coming up later.)
_ma_start_units() {
    [[ $# -gt 0 ]] || return 0
    systemctl reset-failed "$@" 2>/dev/null || true
    systemctl start --job-mode=ignore-dependencies "$@"
}

# The services are up again: drop the record, give the caller its traps back.
_ma_drop_root_end() {
    rm -f "$1"
    trap - HUP INT TERM PIPE
    [[ -z "$2" ]] || eval "$2"      # `trap -p` output, quoted for this
}

# USB serial radios are group dialout. Root never needed the group; a service
# that runs as the operator does.
ma_grant_dialout() {
    getent group dialout >/dev/null || return 0
    id -nG "$1" 2>/dev/null | tr ' ' '\n' | grep -qx dialout && return 0
    usermod -aG dialout "$1"
}

# Convert INSTALLED units that still run as root to the operator (SEC-3; the
# map listens on the LAN). MUST run before a unit is re-rendered: a new unit
# over root-owned files would start and fail to write. Together, because the
# map and the daemon share their folders. Units that were running are stopped,
# converted and started again; units that were not stay stopped. One that does
# not come back puts EVERY unit back as it was, loudly. Signals are ignored
# while services are down (a dropped ssh session must not leave them there),
# and a run cut off by power or SIGKILL is picked up by the next one from the
# record it left (.ma_drop_root: the units that were running).
# Returns 0 converted, 1 nothing to do, 2 not converted (said why).
#   ma_drop_root_units <unit-dir> <unit>...
ma_drop_root_units() {
    local dir="$1" unit user="" group u todo=() active=() bad="" n old_traps record
    shift
    record="$dir/.ma_drop_root"
    if [[ -f "$record" ]]; then
        echo "unit_render: an earlier conversion was cut off; putting its units back and starting over" >&2
        for unit in "$@"; do
            [[ -f "$dir/.$unit.root" ]] && mv -f "$dir/.$unit.root" "$dir/$unit"
        done
        systemctl daemon-reload
        while IFS= read -r unit; do
            [[ -z "$unit" ]] || _ma_start_units "$unit" \
                || echo "unit_render: $unit is DOWN and was running before the cut-off; start it: sudo systemctl start $unit" >&2
        done < "$record"
        rm -f "$record"
    fi
    for unit in "$@"; do
        [[ -f "$dir/$unit" && "$(_ma_unit_user "$dir/$unit")" == root ]] && todo+=("$unit")
    done
    [[ ${#todo[@]} -gt 0 ]] || return 1
    for unit in "${todo[@]}"; do
        u="$(ma_resolve_unit_user "$dir/$unit")" || {
            echo "unit_render: $unit still runs as root — no operator resolved; set MESHANCHOR_OPERATOR=<user> and re-run" >&2
            return 2; }
        [[ -z "$user" || "$user" == "$u" ]] || {
            echo "unit_render: units name two operators ($user, $u); still root — set MESHANCHOR_OPERATOR=<user> and re-run" >&2
            return 2; }
        user="$u"
        # Without the pin the root service kept its data under /root: a
        # converted one would start empty. A human moves that data first, and
        # says so by naming the operator (ma_resolve_unit_user checked it).
        if [[ -z "${MESHANCHOR_OPERATOR:-}" ]] && ! grep -q '^Environment=SUDO_USER=' "$dir/$unit" "$dir/$unit".d/*.conf 2>/dev/null; then
            echo "unit_render: $unit still runs as root — it has no SUDO_USER pin, so its data is under /root (.config/meshanchor, .local/share/meshanchor); copy what you want to keep to the same folders in $user's home, then re-run with MESHANCHOR_OPERATOR=$user" >&2
            return 2
        fi
    done
    group="$(id -gn "$user")" || return 2
    ma_grant_dialout "$user" || {
        echo "unit_render: could not add $user to dialout; units still root" >&2; return 2; }
    # Asked before anything stops, so a refusal costs no restart.
    ma_claim_operator_data "$user" check || {
        echo "unit_render: units still root" >&2; return 2; }
    # Every named unit that runs is stopped, not only the root ones: they
    # share the folders whose owner changes.
    for unit in "$@"; do
        systemctl is-active --quiet "$unit" && active+=("$unit")
    done
    ( IFS=$'\n'; echo "${active[*]:-}" ) > "$record" || {
        echo "unit_render: cannot write $record; units still root" >&2; return 2; }
    old_traps="$(trap -p HUP INT TERM PIPE)"
    trap '' HUP INT TERM PIPE
    if [[ ${#active[@]} -gt 0 ]] && ! systemctl stop "${active[@]}"; then
        _ma_start_units "${active[@]}"
        _ma_drop_root_end "$record" "$old_traps"
        echo "unit_render: could not stop ${active[*]}; units still root" >&2
        return 2
    fi
    for unit in "${todo[@]}"; do
        cp -p "$dir/$unit" "$dir/.$unit.root" || { bad="$unit (no backup)"; break; }
        sed -i -e '/^User=/d' -e '/^Group=/d' -e '/^Environment=SUDO_USER=/d' \
            -e "s|^\[Service\]\$|[Service]\nUser=$user\nGroup=$group\nEnvironment=SUDO_USER=$user|" "$dir/$unit" \
            && [[ "$(_ma_unit_user "$dir/$unit")" == "$user" ]] || { bad="$unit (edit)"; break; }
    done
    [[ -n "$bad" ]] || ma_claim_operator_data "$user" || bad="file ownership"
    systemctl daemon-reload || bad="${bad:-daemon-reload}"
    if [[ -z "$bad" && ${#active[@]} -gt 0 ]]; then
        _ma_start_units "${active[@]}" || bad="start"
        sleep "${MA_DROP_ROOT_SETTLE:-12}"      # longer than RestartSec=10
        for unit in "${active[@]}"; do
            systemctl is-active --quiet "$unit" || bad="$unit did not stay up"
            # One sample can land between two crashes; the counter cannot.
            n="$(systemctl show -p NRestarts --value "$unit")"
            [[ "${n:-0}" == 0 ]] || bad="$unit keeps restarting ($n times)"
        done
    fi
    if [[ -n "$bad" ]]; then
        [[ ${#active[@]} -eq 0 ]] || systemctl stop "${active[@]}"
        for unit in "${todo[@]}"; do
            [[ -f "$dir/.$unit.root" ]] && mv -f "$dir/.$unit.root" "$dir/$unit"
        done
        systemctl daemon-reload
        _ma_start_units ${active[@]+"${active[@]}"} || true
        _ma_drop_root_end "$record" "$old_traps"
        for unit in ${active[@]+"${active[@]}"}; do
            systemctl is-active --quiet "$unit" \
                || echo "unit_render: $unit is DOWN and was running before; start it: sudo systemctl start $unit" >&2
        done
        echo "unit_render: NOT converted — $bad; ${todo[*]} put back as root. Check: journalctl -u ${todo[0]}" >&2
        return 2
    fi
    for unit in "${todo[@]}"; do rm -f "$dir/.$unit.root"; done
    _ma_drop_root_end "$record" "$old_traps"
    echo -e "  ${GREEN:-}✓ now run as $user, not root: ${todo[*]}${NC:-}"
    return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -u
    src="${1:?usage: unit_render.sh <unit-file> [dest-dir]}"
    dst="${2:-/etc/systemd/system}/$(basename "$src")"
    user="$(ma_resolve_unit_user "$dst")" || exit 1
    ma_render_unit "$src" "$dst" "$user" || exit 1
    echo "rendered $(basename "$src") for $user -> $dst (run: systemctl daemon-reload)"
fi

# ma_make_rns_dirs DIR
# Make what is missing of the RNS tree. What is there keeps its owner and mode:
# a chmod on every run took the folder away from rnsd's own user (2026-12-26).
ma_make_rns_dirs() {
    local d
    for d in "$1" "$1/interfaces" "$1/storage" "$1/storage/ratchets" "$1/storage/resources"; do
        [[ -d "$d" ]] && continue
        mkdir -p -m 755 "$d" || return 1
        [[ "$d" == "$1/storage/"* ]] && { chown --reference="$1/storage" "$d" || return 1; }
    done
    return 0
}

# Can USER's rnsd write in the tree? Looked at, because the tool that hands it
# over exits 0 when it had to skip it.
ma_rns_tree_is_for() {
    [[ "$(stat -c '%G %a' "$2" 2>/dev/null)" == "$1 1775" ]]
}

# ma_install_rnsd_unit UNIT RNSD_BIN USER
# Make rnsd.service for USER. A unit that is there, masked included, is kept as
# it is: who rnsd runs as and its options are the operator's (2026-12-26: every
# installer run rewrote it as root). 0 = made, 3 = kept, 1 = not made (said).
ma_install_rnsd_unit() {
    local unit="$1" bin="$2" user="$3" tmp
    [[ -e "$unit" || -L "$unit" ]] && return 3
    if ! _ma_valid_login "$user"; then
        echo "unit_render: rnsd.service NOT made: '$user' is root or not a login here, and rnsd must not run as root. Run the installer with sudo from your own login, or set MESHANCHOR_OPERATOR=<user>" >&2
        return 1
    fi
    tmp="$(mktemp "$unit.XXXXXX")" || return 1
    if ! cat > "$tmp" << RNSD_SERVICE
[Unit]
Description=Reticulum Network Stack Daemon
Documentation=https://reticulum.network
After=network-online.target meshtasticd.service
Wants=network-online.target

# Stop crash-looping after 5 failures in 60 seconds
# (e.g., NomadNet holding port 37428)
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=$user
ExecStart=$bin --config /etc/reticulum --service
Restart=on-failure
RestartSec=5

StandardOutput=journal
StandardError=journal
SyslogIdentifier=rnsd

[Install]
WantedBy=multi-user.target
RNSD_SERVICE
    then
        rm -f "$tmp"
        return 1
    fi
    chmod 644 "$tmp" && mv "$tmp" "$unit" || { rm -f "$tmp"; return 1; }
}
