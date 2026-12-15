#!/usr/bin/env bash
# MeshAnchor — MeshCore chat client wrapper (tmux-detached)
#
# Version: 3
#
# Pairs with templates/systemd/meshcore-chat-user.service. The unit
# launches this wrapper inside a detached tmux session named
# `meshcore-chat`; operators reach the live chat by:
#
#   tmux attach -t meshcore-chat       # type messages, Ctrl-b d to detach
#   ChatPaneHandler "Attach" action    # same thing from the TUI
#
# This wrapper is intentionally minimal — the chat client itself
# (utils/chat_client.py) is the long-lived process. The wrapper:
#   1. Sources ~/.config/meshanchor/chat_pane.env (operator-tunable
#      env file with CHAT_API / default channel / poll interval).
#   2. Resolves a Python interpreter that can import utils.chat_client
#      (prefers the MeshAnchor venv if installed, falls back to the
#      system python3 + PYTHONPATH=/opt/meshanchor/src).
#   3. Waits (up to MESHANCHOR_CHAT_API_WAIT_S, default 45 s) for the
#      local gateway HTTP API on :8081, then refuses-loud with exit 87
#      (mirrors the MeshChatX wrapper's wait-then-refuse; systemd's
#      StartLimitBurst then parks the unit instead of restart-looping
#      forever).
#   4. exec's the client.
#
# Two copiers put this file at ``~/.config/meshanchor/chat_client_wrapper.sh``:
# the ChatPaneHandler's _install_user_unit (always overwrites) and
# scripts/update.sh (only where already installed, byte-compared with
# ``cmp``). Nothing reads the ``Version:`` line — it is for humans.

set -eu

# --------------------------------------------------------------------
# 1. Source the operator-tunable env file (edit via the TUI).
#    File is created on first install from templates/python/chat_pane.env;
#    we never overwrite the user's edits on subsequent installs.
# --------------------------------------------------------------------
ENV_FILE="${HOME}/.config/meshanchor/chat_pane.env"
if [[ -r "${ENV_FILE}" ]]; then
    set -a
    # shellcheck disable=SC1090  # path is computed at runtime
    . "${ENV_FILE}"
    set +a
fi

EXIT_API_UNREACHABLE=87
CHAT_API="${MESHANCHOR_CHAT_API:-http://127.0.0.1:8081}"

err() {
    printf '\n[meshanchor chat_client_wrapper] %s\n' "$*" >&2
    # stderr is the tmux pane, which dies with this script: leave the
    # reason where an operator can still read it after the fact.
    logger -t meshcore-chat -- "$*" 2>/dev/null || true
}

# --------------------------------------------------------------------
# 1. Refuse-loud: gateway daemon must be reachable
# --------------------------------------------------------------------
#    WAIT for the API, then refuse. systemd calls the daemon "Started" the
#    moment it forks (Type=simple); its API binds seconds later, and this
#    USER unit's After=meshanchor-daemon.service could never order against
#    a SYSTEM unit anyway. 2026-12-15 09:27 (meshanchor-server, fork roll):
#    one probe at 09:27:37, API bound 09:27:40 → exit 87 → unit failed.
#    Budget: long enough to outwait a slow daemon, short enough that a
#    daemon that is really down still parks the unit (StartLimitBurst) —
#    each cycle costs budget + curl -m 5 + RestartSec (tests pin both).
#    MESHANCHOR_CHAT_API_WAIT_S exists for tests; a non-integer is refused
#    to the default, never allowed to skip the check (fail-open).
API_WAIT_S="${MESHANCHOR_CHAT_API_WAIT_S:-45}"
if [[ ! "${API_WAIT_S}" =~ ^[0-9]+$ ]]; then
    err "MESHANCHOR_CHAT_API_WAIT_S='${API_WAIT_S}' is not whole seconds — using 45"
    API_WAIT_S=45
fi
API_WAIT_S=$(( 10#${API_WAIT_S} ))
if command -v curl >/dev/null 2>&1; then
    deadline=$(( SECONDS + API_WAIT_S ))
    until curl -sf -m 5 "${CHAT_API}/chat/messages?since=0" >/dev/null; do
        if (( SECONDS >= deadline )); then
            err "Gateway daemon not reachable at ${CHAT_API}/chat/messages" \
                "after ${API_WAIT_S}s"
            err "  Ensure meshanchor-daemon.service is running:"
            err "    sudo systemctl status meshanchor-daemon"
            err "  (the chat pane talks to the daemon, not the radio directly)"
            exit "${EXIT_API_UNREACHABLE}"
        fi
        sleep 1
    done
fi

# --------------------------------------------------------------------
# 2. Resolve Python interpreter + chat_client module
# --------------------------------------------------------------------
PY_BIN=""
if [[ -x /opt/meshanchor/venv/bin/python ]]; then
    PY_BIN="/opt/meshanchor/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY_BIN="$(command -v python3)"
else
    err "python3 not found on PATH"
    exit 2
fi

export PYTHONPATH="/opt/meshanchor/src${PYTHONPATH:+:${PYTHONPATH}}"
export PYTHONUNBUFFERED=1
export MESHANCHOR_CHAT_API="${CHAT_API}"

# --------------------------------------------------------------------
# 3. Exec the chat client
# --------------------------------------------------------------------
exec "${PY_BIN}" -m utils.chat_client "$@"
