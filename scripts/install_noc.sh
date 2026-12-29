#!/bin/bash
#
# MeshAnchor NOC Stack Installer
#
# Installs the complete NOC stack:
#   - meshtasticd (Meshtastic daemon) - auto-detects USB or SPI radio
#   - Reticulum/RNS (rnsd)
#   - MeshAnchor (orchestrates everything)
#
# Supports:
#   - USB Serial radios (T-Beam, Heltec, RAK USB) → Python CLI
#   - Native SPI radios (Meshtoad, RAK HAT) → Native meshtasticd binary
#
# Usage:
#   sudo bash scripts/install_noc.sh
#
# Options:
#   --with-meshtasticd    Install/manage meshtasticd (Meshtastic radio).
#   --skip-meshtasticd    Never touch meshtasticd.
#                         Neither flag: "auto" — a box that ALREADY has meshtasticd
#                         keeps the ownership prompt (a re-run never demotes it);
#                         a fresh box skips it (MeshAnchor is MeshCore-primary).
#                         With several meshtasticd flags, the LAST one wins.
#   --skip-rns            Don't install Reticulum
#   --client-only         Only install MeshAnchor as client (no daemons)
#   --force-native        Force native meshtasticd (for SPI radios)
#   --force-python        Force Python meshtastic CLI (for USB radios)
#

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Defaults
# MeshCore-primary: meshtasticd is opt-in on a FRESH box (domain audit
# 2026-10-18). "auto" is resolved after [1/8] detection: an existing
# meshtasticd keeps today's ownership path — a re-run must never silently
# demote a box that uses it to unmanaged (review 2026-10-18 F1).
INSTALL_MESHTASTICD=auto
INSTALL_RNS=true
INSTALL_DIR="/opt/meshanchor"
VENV_DIR="$INSTALL_DIR/venv"
MESHTASTICD_CONFIG_DIR="/etc/meshtasticd"
UDEV_RULES_FILE="/etc/udev/rules.d/99-meshtastic.rules"  # never env-overridable (a root write)
FORCE_NATIVE=false
FORCE_PYTHON=false

# Architecture detection
ARCH=$(dpkg --print-architecture 2>/dev/null || uname -m)
case $ARCH in
    aarch64|arm64) ARCH="arm64" ;;
    armv7l|armhf) ARCH="armhf" ;;
    x86_64|amd64) ARCH="amd64" ;;
esac

# OpenSUSE Build Service repo for native meshtasticd
# Supports: Debian_12, Debian_13, Debian_Testing, Raspbian_12, Ubuntu_24.04, etc.
OBS_BASE_URL="https://download.opensuse.org/repositories/network:/Meshtastic:/beta"

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --with-meshtasticd)
            INSTALL_MESHTASTICD=true
            shift
            ;;
        --skip-meshtasticd)
            INSTALL_MESHTASTICD=false
            shift
            ;;
        --skip-rns)
            INSTALL_RNS=false
            shift
            ;;
        --client-only)
            INSTALL_MESHTASTICD=false
            INSTALL_RNS=false
            shift
            ;;
        --force-native)
            FORCE_NATIVE=true
            INSTALL_MESHTASTICD=true  # a meshtasticd mode implies meshtasticd
            shift
            ;;
        --force-python)
            FORCE_PYTHON=true
            INSTALL_MESHTASTICD=true  # a meshtasticd mode implies meshtasticd
            shift
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            exit 1
            ;;
    esac
done

echo -e "${CYAN}"
echo "╔═══════════════════════════════════════════════════════════╗"
echo "║        MeshAnchor NOC Stack Installer                      ║"
echo "║        Network Operations Center for Mesh Networks        ║"
echo "╚═══════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# Check root
if [[ $EUID -ne 0 ]]; then
   echo -e "${RED}Error: This script must be run as root${NC}"
   echo "Please run: sudo bash $0"
   exit 1
fi

# Hardened install primitives (ensure_pip + checked pip/apt + import verify +
# service confirm + the install transcript). Sourced by the script's own dir so
# it works regardless of CWD.
MF_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/install_common.sh
source "$MF_SCRIPT_DIR/lib/install_common.sh"
mf_log_init

# The installer installs $INSTALL_DIR (cloned/updated from GitHub below), not
# the checkout it was run from — say so when those differ, or local edits
# silently never run (domain audit 2026-10-18).
ma_warn_foreign_checkout() {
    local ran_from install_dir
    ran_from="$(cd "$1" 2>/dev/null && pwd -P)"
    install_dir="$(cd "$2" 2>/dev/null && pwd -P || echo "$2")"
    if [[ -n "$ran_from" && "$ran_from" != "$install_dir" ]]; then
        echo -e "  ${YELLOW}⚠ Running from ${ran_from} — that checkout is NOT the code that gets installed.${NC}"
        echo -e "  ${YELLOW}  This installer installs ${2} (synced from GitHub). To install your own${NC}"
        echo -e "  ${YELLOW}  checkout, clone it there: sudo git clone <repo> ${2}${NC}"
    fi
}
ma_warn_foreign_checkout "$MF_SCRIPT_DIR/.." "$INSTALL_DIR"


# ─────────────────────────────────────────────────────────────────
# Radio Type Detection Functions
# ─────────────────────────────────────────────────────────────────

detect_hardware_hints() {
    # Detect available hardware and report findings (does NOT decide radio type)
    # Sets: HW_HAS_SPI, HW_HAS_USB, HW_HAS_CH341, HW_USB_DEVS
    HW_HAS_SPI=false
    HW_HAS_USB=false
    HW_HAS_CH341=false
    HW_USB_DEVS=""

    # Check for CH341 (Meshtoad USB-to-SPI adapter)
    if dmesg 2>/dev/null | grep -qi "ch341.*spi\|ch341-spi"; then
        HW_HAS_CH341=true
    fi

    # Check for SPI devices
    if [[ -e /dev/spidev0.0 ]] || [[ -e /dev/spidev0.1 ]]; then
        HW_HAS_SPI=true
    fi

    # Check for USB serial devices
    HW_USB_DEVS=$(ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | tr '\n' ' ')
    if [[ -n "$HW_USB_DEVS" ]]; then
        HW_HAS_USB=true
    fi
}

ask_radio_type() {
    # Ask user what radio they have, showing detected hardware as hints
    # Returns (stdout): "spi", "usb", or "none"
    # All display output goes to stderr so it doesn't pollute the return value

    detect_hardware_hints

    echo "" >&2
    echo -e "  ${BOLD}Hardware detected:${NC}" >&2
    if $HW_HAS_SPI; then
        echo -e "    ${GREEN}✓${NC} SPI bus available (/dev/spidev0.*)" >&2
    fi
    if $HW_HAS_CH341; then
        echo -e "    ${GREEN}✓${NC} CH341 USB-to-SPI adapter (Meshtoad)" >&2
    fi
    if $HW_HAS_USB; then
        echo -e "    ${GREEN}✓${NC} USB serial ports: $HW_USB_DEVS" >&2
    fi
    if ! $HW_HAS_SPI && ! $HW_HAS_USB && ! $HW_HAS_CH341; then
        echo -e "    ${YELLOW}!${NC} No LoRa hardware detected yet" >&2
    fi
    echo "" >&2

    # Try whiptail first (raspi-config style)
    if command -v whiptail &>/dev/null; then
        local DEFAULT_ITEM="none"
        if $HW_HAS_SPI || $HW_HAS_CH341; then
            DEFAULT_ITEM="spi"
        elif $HW_HAS_USB; then
            DEFAULT_ITEM="usb"
        fi

        local CHOICE
        flush_terminal_input
        CHOICE=$(whiptail --title "Radio Type" \
            --default-item "$DEFAULT_ITEM" \
            --menu \
            "What type of LoRa radio is connected to this device?\n\nSelect your hardware:" \
            15 60 3 \
            -- \
            "spi"  "meshtasticd radio: Pi HAT or CH341 USB stick (MeshToad)" \
            "usb"  "USB Meshtastic node (T-Beam, Heltec, RAK) - no daemon" \
            "none" "No radio connected / install later" \
            3>&1 1>&2 2>&3) || CHOICE="none"

        echo "$CHOICE"
        return
    fi

    # Fallback: simple text menu
    echo -e "  ${BOLD}What type of LoRa radio is connected?${NC}" >&2
    echo "    1) meshtasticd radio: Pi HAT, or CH341 USB stick (MeshToad, MeshStick)" >&2
    echo "    2) USB Meshtastic node (T-Beam, Heltec, RAK USB) - needs no meshtasticd" >&2
    echo "    3) No radio / install later" >&2
    echo "" >&2
    read -rp "  Select [1/2/3]: " radio_choice
    case "$radio_choice" in
        1) echo "spi" ;;
        2) echo "usb" ;;
        *) echo "none" ;;
    esac
}

get_usb_device() {
    # Find the first USB serial device
    for dev in /dev/ttyUSB* /dev/ttyACM*; do
        if [[ -e "$dev" ]]; then
            echo "$dev"
            return
        fi
    done
    echo ""
}

load_ch341_driver() {
    # Load CH341 kernel module if needed
    if ! lsmod | grep -q ch341; then
        echo -e "  ${CYAN}Loading CH341 driver...${NC}"
        modprobe ch341 2>/dev/null || true
        sleep 1
    fi
}

flush_terminal_input() {
    # Drain stale keystrokes before launching whiptail dialogs.
    # Without this, buffered input (from user typing during apt install etc.)
    # can cause whiptail to immediately process Enter/Escape and close.
    # Mirrors termios.tcflush() in src/launcher_tui/backend.py:106-109
    read -t 0.1 -n 10000 discard < /dev/tty 2>/dev/null || true
}

classify_template() {
    # ONE rule with the TUI: scripts/overlay_kind.py -> classify_overlay(),
    # judged on CONTENT (B7, 2026-09-30). The filename lied both ways:
    # `*-usb.yaml` held `Serial:` files meshtasticd ignores (no `Serial:`
    # key), upstream `lora-usb-*` held real CH341 configs. Prints
    # spi (Pi HAT) | usb (CH341 USB-SPI stick) | display (aux: not a radio) |
    # ignored. The helper is the checkout RUNNING this script ($MF_SCRIPT_DIR),
    # never the install dir — which may not be synced yet (reader pair,
    # 2026-09-30). Only stdout is the answer; anything outside the closed
    # vocabulary, or a failed run, is `ignored` AND said on stderr.
    local kind errf
    errf=$(mktemp)
    kind=$(python3 -B "$MF_SCRIPT_DIR/overlay_kind.py" "$1" 2>"$errf") || kind="!failed"
    case "$kind" in
        ch341) echo "usb" ;;
        spi)   echo "spi" ;;
        aux)   echo "display" ;;
        ignored) echo "ignored" ;;
        *)
            # Say it: a helper that cannot run would otherwise empty every
            # hardware menu without a word (unobservable != no templates).
            echo -e "  ${YELLOW}⚠ cannot classify $(basename "$1") — not offered: $(tr '\n' ' ' < "$errf")${NC}" >&2
            echo "ignored" ;;
    esac
    rm -f "$errf"
}

is_radio_overlay() {
    # A config.d file that really configures a radio (Pi HAT or CH341 stick).
    # A leftover `Serial:` overlay or a display overlay does not.
    case "$(classify_template "$1")" in spi|usb) return 0 ;; *) return 1 ;; esac
}

first_radio_overlay() {
    # The first radio overlay in a config.d/, or nothing.
    local f
    for f in "$1"/*.yaml; do
        [[ -f "$f" ]] || continue
        if is_radio_overlay "$f"; then echo "$f"; return; fi
    done
}

get_template_description() {
    # Return human-readable description for a hardware template.
    # Built-in lookup from RADIO_TEMPLATES (src/core/meshtasticd_templates.py),
    # then fallback to first comment line, then filename.
    # Mirrors src/launcher_tui/handlers/meshtasticd_radio.py:298-321
    local file="$1"
    local stem
    stem=$(basename "$file" .yaml)

    case "$stem" in
        # USB radios (CH341 USB-SPI boards; standalone USB nodes need no overlay)
        lora-pinedio-usb-sx1262)  echo "Pinedio USB (CH341 + SX1262)" ;;
        lora-usb-meshtoad-e22)    echo "MeshToad E22 USB (CH341 + SX1262)" ;;
        meshtoad-spi)        echo "Meshtoad/MeshStick USB (CH341 + SX1262)" ;;
        # SPI radios
        meshadv-pi-hat)      echo "MeshAdv-Pi-Hat 1W (SX1262, GPS)" ;;
        meshadv-mini)        echo "MeshAdv-Mini (SX1262, GPS, +22dBm)" ;;
        meshadv-pi-v1.1)     echo "MeshAdv-Pi v1.1 (SX1262)" ;;
        waveshare-sx1262)    echo "Waveshare SX1262 LoRa HAT" ;;
        rak-hat-spi)         echo "RAK WisLink / RAK2287 SPI HAT" ;;
        adafruit-rfm9x)      echo "Adafruit RFM9x Bonnet (SX1276)" ;;
        femtofox)            echo "FemtoFox LoRa Board (SX1262)" ;;
        ebyte-e22-900m30s)   echo "Ebyte E22-900M30S 1W (915MHz)" ;;
        ebyte-e22-400m30s)   echo "Ebyte E22-400M30S 1W (433MHz)" ;;
        elecrow-rfm95)       echo "Elecrow RFM95 HAT (SX1276)" ;;
        seeed-sensecap)      echo "Seeed SenseCAP E5 HAT (SX1262)" ;;
        # Upstream-named SPI templates
        lora-Adafruit-RFM9x)       echo "Adafruit RFM9x (upstream, SX1276)" ;;
        lora-MeshAdv-900M30S)       echo "MeshAdv E22-900M30S 1W (SX1262)" ;;
        lora-MeshAdv-Mini-900M22S)  echo "MeshAdv Mini E22-900M22S (SX1262)" ;;
        lora-RAK6421-13300-slot1)   echo "RAK6421 Pi-HAT RAK13300 Slot 1" ;;
        lora-RAK6421-13300-slot2)   echo "RAK6421 Pi-HAT RAK13300 Slot 2" ;;
        lora-meshstick-1262)        echo "MeshStick 1262 SPI (CH341)" ;;
        lora-piggystick-lr1121)     echo "PiggyStick LR1121 (CH341)" ;;
        lora-lyra-picocalc-wio-sx1262) echo "Lyra PicoCalc WIO SX1262" ;;
        lora-raxda-rock2f-starter-edition-hat) echo "Radxa Rock 2F Starter HAT" ;;
        lora-starter-edition-sx1262-i2c) echo "Starter Edition SX1262 I2C HAT" ;;
        lora-waveshare-sxxx)        echo "Waveshare SX126X XXXM HAT" ;;
        lora-ws-raspberry-pi-pico-to-rpi-adapter) echo "Waveshare Pico-to-RPi Adapter" ;;
        lora-ws-raspberry-pico-to-orangepi-03) echo "Waveshare SX1262 Orange Pi Zero3" ;;
        # Displays
        display-waveshare-1-44)  echo "Waveshare 1.44in LCD HAT (ST7735S)" ;;
        display-waveshare-2.8)   echo "Waveshare 2.8in LCD + Touch (ST7789)" ;;
        *)
            # Fallback: first comment line from file (strip all leading #)
            local desc
            desc=$(grep "^#" "$file" 2>/dev/null | head -1 | sed 's/^#[# ]*//' | head -c 55)
            if [[ -n "$desc" ]]; then
                echo "$desc"
            else
                echo "$stem"
            fi
            ;;
    esac
}

# Which meshtasticd service this box runs is decided in ONE place, for this
# script and the app: src/utils/meshtasticd_setup.py. It keeps a service somebody
# chose, never writes a root one for a new radio, and never makes an existing
# radio come back as a new node.
MESHTASTICD_UNIT_OK=true
settle_meshtasticd_unit() {
    local said
    if said=$(PYTHONDONTWRITEBYTECODE=1 python3 "$INSTALL_DIR/src/utils/meshtasticd_setup.py" 2>&1); then
        echo -e "  ${GREEN}✓ meshtasticd service: ${said}${NC}"
    else
        echo -e "  ${RED}✗ meshtasticd service NOT set up: ${said}${NC}" >&2
        MESHTASTICD_UNIT_OK=false
        return 1
    fi
}

# The `meshtastic` command, for a radio that meshtasticd runs. The gateway steps
# need it. Until 2026-12-28 it came only when the meshtasticd package FAILED to
# install (MeshForge's stranger drill 52425661673). One that is there, pipx
# included, is left alone. A failure is said, and the install goes on: the radio
# works without it.
ensure_meshtastic_cli() {
    local home
    home="$(ma_resolve_unit_user "" 2>/dev/null || true)"
    home="${home:+$(getent passwd "$home" | cut -d: -f6)}"
    if command -v meshtastic &>/dev/null || [[ -n "$home" && -x "$home/.local/bin/meshtastic" ]]; then
        echo -e "  ${GREEN}✓ meshtastic command already installed${NC}"
    elif mf_pip_install python3 $PIP_ARGS --ignore-installed -q meshtastic paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
        echo -e "  ${GREEN}✓ meshtastic command installed${NC}"
    else
        echo -e "  ${YELLOW}⚠ The meshtastic command could not be installed (see ${MF_INSTALL_LOG:-console}).${NC}"
        echo -e "  ${YELLOW}  In the app: Configuration > Software Updates > Update Meshtastic CLI${NC}"
    fi
}

# A placeholder only where there is no service at all: it must never replace a
# radio's own unit because its program was not found this minute.
no_meshtasticd_unit() { ! systemctl cat meshtasticd.service &>/dev/null; }

deploy_meshanchor_templates() {
    # Deploy MeshAnchor's curated hardware templates to available.d/.
    # Uses cp -f to overwrite system templates (which have garbage descriptions)
    # with MeshAnchor's curated versions (which have proper # Description headers).
    # Must be called AFTER apt install meshtasticd to overwrite dpkg's copies.
    if [[ -d "$INSTALL_DIR/templates/available.d" ]]; then
        mkdir -p "$MESHTASTICD_CONFIG_DIR/available.d"
        cp -f "$INSTALL_DIR/templates/available.d/"*.yaml \
            "$MESHTASTICD_CONFIG_DIR/available.d/" 2>/dev/null || true
        local deployed
        deployed=$(ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | wc -l)
        echo -e "  ${GREEN}✓ Deployed ${deployed} hardware templates to available.d/${NC}"
    else
        echo -e "  ${YELLOW}⚠ templates/available.d/ not found in $INSTALL_DIR${NC}"
    fi
}

install_hat_overlay() {
    # Activate ONE template into config.d/ — SANITIZED, never a raw cp (#58).
    # A config.d/ overlay overrides config.yaml, so a template carrying
    # Webserver:/TCP:/Logging:/MQTT:/... moves the daemon's ports out from
    # under the box (moc3's `Webserver: Port: 443` rode in on a raw cp of an
    # upstream template). Same function the TUI uses
    # (utils.meshtasticd_overlay.sanitize_hat_overlay) via
    # scripts/sanitize_overlay.py — ONE rule. A failure installs NOTHING and
    # says so: fail loud, never fall back to cp. Twin of MeshForge's.
    local src="$1" dst_dir="$2"
    mkdir -p "$dst_dir"
    if python3 "$INSTALL_DIR/scripts/sanitize_overlay.py" "$src" "$dst_dir/"; then
        return 0
    fi
    echo -e "  ${RED}✗ Overlay NOT installed: $(basename "$src") — sanitizer failed (see above)${NC}" >&2
    echo -e "  ${YELLOW}  Fix: sudo python3 $INSTALL_DIR/scripts/sanitize_overlay.py $src $dst_dir/${NC}" >&2
    return 1
}

detect_os_repo() {
    # Detect OS and return the correct OpenSUSE Build Service repo name
    # Returns: Debian_12, Debian_13, Raspbian_12, Ubuntu_24.04, etc.

    if [[ ! -f /etc/os-release ]]; then
        echo "Debian_12"  # Fallback
        return
    fi

    # shellcheck source=/dev/null
    source /etc/os-release

    local os_name="${ID}"
    local version="${VERSION_ID:-}"
    local version_codename="${VERSION_CODENAME:-}"

    case "$os_name" in
        debian)
            case "$version" in
                12) echo "Debian_12" ;;
                13) echo "Debian_13" ;;
                *)
                    # Use codename for sid/testing
                    case "$version_codename" in
                        bookworm) echo "Debian_12" ;;
                        trixie)   echo "Debian_13" ;;
                        sid)      echo "Debian_Unstable" ;;
                        *)        echo "Debian_Testing" ;;
                    esac
                    ;;
            esac
            ;;
        raspbian)
            case "$version" in
                12) echo "Raspbian_12" ;;
                11) echo "Raspbian_11" ;;
                *)  echo "Raspbian_12" ;;  # Fallback to latest supported
            esac
            ;;
        ubuntu)
            case "$version" in
                24.04|24.10) echo "xUbuntu_24.04" ;;
                22.04)       echo "xUbuntu_22.04" ;;
                20.04)       echo "xUbuntu_20.04" ;;
                *)           echo "xUbuntu_24.04" ;;  # Fallback to latest
            esac
            ;;
        *)
            # Fallback: try Debian version if it's a Debian derivative
            if [[ -n "$version" ]]; then
                echo "Debian_${version%%.*}"
            else
                echo "Debian_12"
            fi
            ;;
    esac
}

add_meshtastic_repo() {
    # Add OpenSUSE Build Service meshtastic repo for the detected OS
    local os_repo
    os_repo=$(detect_os_repo)

    echo -e "  ${CYAN}Adding Meshtastic repo for ${BOLD}${os_repo}${NC}"

    local repo_url="${OBS_BASE_URL}/${os_repo}/"
    local key_url="${OBS_BASE_URL}/${os_repo}/Release.key"

    # Add repo
    echo "deb ${repo_url} /" > /etc/apt/sources.list.d/meshtastic.list

    # Add GPG key
    curl -fsSL "$key_url" | gpg --dearmor > /etc/apt/trusted.gpg.d/meshtastic.gpg 2>/dev/null

    # Update apt cache
    if ! apt-get update -qq 2>/dev/null; then
        echo -e "  ${YELLOW}Warning: apt update had errors (repo may be unavailable)${NC}"
        return 1
    fi

    return 0
}

# ─────────────────────────────────────────────────────────────────
# Detect existing installations
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[1/8] Checking existing installations...${NC}"

MESHTASTICD_EXISTS=false
RNS_EXISTS=false
MESHANCHOR_EXISTS=false

# EXACT unit or the binary — not any unit NAME containing the substring
# (meshtasticd-restart.timer / -mudp-guard stay after an apt remove; review R2).
MESHTASTICD_EVIDENCE=""
if systemctl list-unit-files --no-legend meshtasticd.service 2>/dev/null | grep -q .; then
    MESHTASTICD_EVIDENCE="meshtasticd.service"
elif command -v meshtasticd &>/dev/null; then
    MESHTASTICD_EVIDENCE="$(command -v meshtasticd)"
fi
if [[ -n "$MESHTASTICD_EVIDENCE" ]]; then
    MESHTASTICD_EXISTS=true
    echo -e "  ${YELLOW}⚡ meshtasticd already installed (${MESHTASTICD_EVIDENCE})${NC}"
fi

if command -v rnsd &> /dev/null; then
    RNS_EXISTS=true
    echo -e "  ${YELLOW}⚡ Reticulum (RNS) already installed${NC}"
fi

if [[ -d "$INSTALL_DIR" ]]; then
    MESHANCHOR_EXISTS=true
    echo -e "  ${YELLOW}⚡ MeshAnchor already installed${NC}"
fi

if ! $MESHTASTICD_EXISTS && ! $RNS_EXISTS && ! $MESHANCHOR_EXISTS; then
    echo -e "  ${GREEN}✓ Fresh installation${NC}"
fi

# Resolve the meshtasticd default now that we know what the box has.
# $3 = meshtasticd's `systemctl is-enabled` state. A meshtasticd someone
# stopped+disabled (or masked) is a human decision: auto leaves it alone
# (review R2) — --with-meshtasticd still manages it.
ma_resolve_meshtasticd() {
    local choice="$1" exists="$2" enabled="${3:-}"
    if [[ "$choice" == "auto" ]]; then
        if [[ "$exists" == "true" && "$enabled" != "disabled" && "$enabled" != "masked" ]]; then
            echo true
        else
            echo false
        fi
    else
        echo "$choice"
    fi
}
_mtd_choice="$INSTALL_MESHTASTICD"
_mtd_enabled="$(systemctl is-enabled meshtasticd 2>/dev/null || true)"
INSTALL_MESHTASTICD="$(ma_resolve_meshtasticd "$INSTALL_MESHTASTICD" "$MESHTASTICD_EXISTS" "$_mtd_enabled")"
if [[ "$_mtd_choice" == "auto" ]]; then
    if $INSTALL_MESHTASTICD; then
        echo -e "  ${CYAN}→ meshtasticd already on this box (${MESHTASTICD_EVIDENCE}) — keeping it in scope (--skip-meshtasticd to leave it alone)${NC}"
    elif $MESHTASTICD_EXISTS; then
        echo -e "  ${CYAN}→ meshtasticd is ${_mtd_enabled} here — leaving it alone (--with-meshtasticd to manage it)${NC}"
    else
        echo -e "  ${CYAN}→ meshtasticd not installed — skipping it (MeshCore-primary; --with-meshtasticd to add it)${NC}"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# Handle existing meshtasticd
# ─────────────────────────────────────────────────────────────────
if $MESHTASTICD_EXISTS && $INSTALL_MESHTASTICD; then
    echo ""
    echo -e "${YELLOW}═══ Existing meshtasticd Detected ═══${NC}"
    echo ""
    echo "  MeshAnchor can work in different modes:"
    echo ""
    echo -e "  ${BOLD}1)${NC} Take ownership ${GREEN}(Recommended)${NC}"
    echo "     MeshAnchor manages meshtasticd as part of NOC stack"
    echo ""
    echo -e "  ${BOLD}2)${NC} Connect as client"
    echo "     Use existing meshtasticd without managing it"
    echo ""
    echo -e "  ${BOLD}3)${NC} Skip meshtasticd setup"
    echo "     Install MeshAnchor only, configure later"
    echo ""
    echo -e "  ${BOLD}q)${NC} Quit installer"
    echo ""

    if [[ -c /dev/tty ]]; then
        read -p "  Select mode [1/2/3/q] (default: 1): " -n 1 -r mode_choice < /dev/tty
        echo ""
        case $mode_choice in
            2)
                INSTALL_MESHTASTICD=false
                echo -e "  ${CYAN}→ Client mode selected${NC}"
                ;;
            3)
                INSTALL_MESHTASTICD=false
                echo -e "  ${CYAN}→ Skipping meshtasticd setup${NC}"
                ;;
            q|Q|0)
                echo -e "  ${YELLOW}→ Installation cancelled${NC}"
                exit 0
                ;;
            *)
                echo -e "  ${GREEN}→ Taking ownership of meshtasticd${NC}"
                ;;
        esac
    fi
fi

# ─────────────────────────────────────────────────────────────────
# System dependencies
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[2/8] Installing system dependencies...${NC}"

# Show detected OS
OS_REPO=$(detect_os_repo)
if [[ -f /etc/os-release ]]; then
    # shellcheck source=/dev/null
    source /etc/os-release
    echo -e "  ${CYAN}Detected: ${BOLD}${PRETTY_NAME:-$ID}${NC} → repo: ${BOLD}${OS_REPO}${NC}"
fi

apt-get update -qq
# Checked apt (no &>/dev/null swallow); ✓ only on a real success.
if mf_apt_install \
    python3 python3-pip python3-venv \
    python3-msgpack python3-yaml \
    unattended-upgrades \
    git wget curl gnupg \
    libusb-1.0-0 \
    mosquitto mosquitto-clients; then
    echo -e "  ${GREEN}✓ System dependencies installed${NC}"
else
    echo -e "  ${RED}✗ System dependency install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# OS security updates — unattended-upgrades (added 2026-09-06)
# ─────────────────────────────────────────────────────────────────
# 9 of 10 fleet boxes were imaged WITHOUT unattended-upgrades and nothing
# ever noticed: every trixie box sat on 35 pending security updates and the
# python stack drifted years behind (urllib3 1.26.12 on one box). The package
# is in the apt list above; this makes sure the periodic config that actually
# turns it on exists. Never overwrite an operator's own 20auto-upgrades —
# only write it when absent. Security-origin only (the package default); it
# does not touch the Meshtastic repo or reboot anything.
AUTO_UPGRADES_CONF="/etc/apt/apt.conf.d/20auto-upgrades"
if [[ ! -f "$AUTO_UPGRADES_CONF" ]]; then
    printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > "$AUTO_UPGRADES_CONF"
    echo -e "  ${GREEN}✓ Enabled periodic security updates (${AUTO_UPGRADES_CONF})${NC}"
fi
if systemctl enable --now unattended-upgrades >/dev/null 2>&1; then
    echo -e "  ${GREEN}✓ unattended-upgrades service enabled${NC}"
else
    echo -e "  ${YELLOW}⚠ unattended-upgrades service could not be enabled — check: systemctl status unattended-upgrades${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Detect PEP 668 via the shared SSOT detector (replaces the local glob)
# ─────────────────────────────────────────────────────────────────
PIP_ARGS="$(mf_pip_args python3)"
if mf_pep668_active python3; then
    echo -e "${YELLOW}  Detected: Externally managed Python (PEP 668)${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Fix known ALSA udev packaging bug (RPi OS)
# 90-alsa-restore.rules may have GOTO targets with no matching LABEL
# ─────────────────────────────────────────────────────────────────
ALSA_RULES="/usr/lib/udev/rules.d/90-alsa-restore.rules"
if [[ -f "$ALSA_RULES" ]] && [[ ! -f /etc/udev/rules.d/90-alsa-restore.rules ]]; then
    NEEDS_FIX=false
    while IFS= read -r goto_label; do
        if ! grep -q "LABEL=\"$goto_label\"" "$ALSA_RULES"; then
            NEEDS_FIX=true
            break
        fi
    done < <(grep -oP 'GOTO="\K[^"]+' "$ALSA_RULES" | sort -u)

    if $NEEDS_FIX; then
        echo -e "  ${YELLOW}Fixing broken ALSA udev rules (RPi OS packaging bug)...${NC}"
        cp "$ALSA_RULES" /etc/udev/rules.d/90-alsa-restore.rules
        # Append missing LABEL declarations before EOF
        while IFS= read -r goto_label; do
            if ! grep -q "LABEL=\"$goto_label\"" "$ALSA_RULES"; then
                echo "LABEL=\"$goto_label\"" >> /etc/udev/rules.d/90-alsa-restore.rules
                echo "    Added missing LABEL=\"$goto_label\""
            fi
        done < <(grep -oP 'GOTO="\K[^"]+' "$ALSA_RULES" | sort -u)
        udevadm control --reload-rules 2>/dev/null || true
        echo -e "  ${GREEN}ALSA udev rules fixed${NC}"
    fi
fi

# ─────────────────────────────────────────────────────────────────
# Install meshtasticd (auto-detect USB vs SPI)
# ─────────────────────────────────────────────────────────────────
if $INSTALL_MESHTASTICD; then
    echo -e "${CYAN}[3/8] Installing meshtasticd...${NC}"

    # Radio udev rules: 0660 + GROUP, never world-open (SEC-3/A twin of
    # MeshForge 414fd292). The function settles the groups FIRST (spi exists,
    # the operator is in dialout — this installer granted dialout to nobody and
    # 0666 masked it), then writes the rules only when the file is absent.
    # A plain assignment so set -e stops HERE, before any grant or rule, when
    # the operator cannot be resolved (MESHANCHOR_OPERATOR=<user> overrides).
    # shellcheck source=lib/unit_render.sh
    . "$MF_SCRIPT_DIR/lib/unit_render.sh"
    # shellcheck source=lib/radio_udev.sh
    . "$MF_SCRIPT_DIR/lib/radio_udev.sh"
    RADIO_OPERATOR="$(ma_resolve_unit_user "")"
    ma_install_radio_udev "$UDEV_RULES_FILE" "$RADIO_OPERATOR"
    sleep 1  # let udev settle before detection

    # Load CH341 driver if present (Meshtoad)
    load_ch341_driver

    # Determine radio type - ask user with hardware hints
    if $FORCE_NATIVE; then
        RADIO_TYPE="spi"
        echo -e "  ${CYAN}Radio type forced: ${BOLD}spi${NC} (--force-native)"
    elif $FORCE_PYTHON; then
        RADIO_TYPE="usb"
        echo -e "  ${CYAN}Radio type forced: ${BOLD}usb${NC} (--force-python)"
    else
        RADIO_TYPE=$(ask_radio_type)
    fi

    echo -e "  ${CYAN}Selected radio type: ${BOLD}${RADIO_TYPE}${NC}"

    # Create meshtasticd config directory structure (if not exists)
    echo "  Creating /etc/meshtasticd/ structure..."
    mkdir -p "$MESHTASTICD_CONFIG_DIR"/{available.d,config.d,ssl}
    chmod 700 "$MESHTASTICD_CONFIG_DIR/ssl"

    # MeshAnchor hardware templates are deployed AFTER apt install meshtasticd
    # (via deploy_meshanchor_templates) so they overwrite dpkg's copies which
    # lack proper description comments. See Issue #33: whiptail non-interactive.

    # Deploy config.yaml if missing
    if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
        if [[ -f "$INSTALL_DIR/templates/config.yaml" ]]; then
            cp "$INSTALL_DIR/templates/config.yaml" "$MESHTASTICD_CONFIG_DIR/config.yaml"
            echo -e "  ${GREEN}✓ Created config.yaml${NC}"
        fi
    else
        echo -e "  ${GREEN}✓ config.yaml already exists${NC}"
    fi

    echo -e "  ${CYAN}Available hardware configs:${NC}"
    if ls "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | head -5 >/dev/null; then
        ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | head -10 | xargs -I {} basename {} | sed 's/^/    - /'
        AVAIL_COUNT=$(ls -1 "$MESHTASTICD_CONFIG_DIR/available.d/"*.yaml 2>/dev/null | wc -l)
        if [[ "$AVAIL_COUNT" -gt 10 ]]; then
            echo "    ... and $((AVAIL_COUNT - 10)) more"
        fi
    else
        echo -e "  ${YELLOW}⚠ No templates deployed — TUI will generate from built-in list${NC}"
    fi

    # Install appropriate daemon based on radio type
    case "$RADIO_TYPE" in
        spi)
            echo -e "  ${CYAN}Installing native meshtasticd for SPI radio...${NC}"

            NATIVE_INSTALLED=false

            # Check if already installed
            if command -v meshtasticd &>/dev/null; then
                INSTALLED_VERSION=$(meshtasticd --version 2>/dev/null || echo "unknown")
                echo -e "  ${GREEN}✓ Native meshtasticd already installed (${INSTALLED_VERSION})${NC}"
                NATIVE_INSTALLED=true
                deploy_meshanchor_templates
            else
                # Add OpenSUSE Build Service repo and install via apt
                if add_meshtastic_repo; then
                    echo -e "  ${CYAN}Installing meshtasticd via apt (this may take a minute)...${NC}"
                    # config.yaml was written above, so the package asks about
                    # it: mf_apt_install answers, and shows what apt says
                    if mf_apt_install meshtasticd; then
                        # Verify it actually installed
                        if command -v meshtasticd &>/dev/null; then
                            INSTALLED_VERSION=$(meshtasticd --version 2>/dev/null || echo "unknown")
                            echo -e "  ${GREEN}✓ Native meshtasticd installed (${INSTALLED_VERSION})${NC}"
                            NATIVE_INSTALLED=true
                            deploy_meshanchor_templates
                        else
                            echo -e "  ${RED}Package installed but binary not found${NC}"
                        fi
                    else
                        echo -e "  ${RED}Failed to install meshtasticd via apt${NC}"
                    fi
                else
                    echo -e "  ${RED}Failed to add Meshtastic repo${NC}"
                fi

                # If native install failed, fall back to Python CLI
                if ! $NATIVE_INSTALLED; then
                    echo -e "  ${YELLOW}Native meshtasticd required for SPI radios${NC}"
                    echo -e "  ${YELLOW}Install from: https://meshtastic.org/docs/software/linux-native/${NC}"
                    if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q meshtastic paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                        echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                        exit 1
                    fi

                    # Create placeholder service explaining the requirement
                    if no_meshtasticd_unit; then
                    cat > /etc/systemd/system/meshtasticd.service << 'SPI_NEEDS_NATIVE'
[Unit]
Description=Meshtastic (Native daemon required for SPI)
Documentation=https://meshtastic.org/docs/software/linux-native/

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/echo "SPI radios require native meshtasticd. Install from meshtastic.org then run: meshanchor"

[Install]
WantedBy=multi-user.target
SPI_NEEDS_NATIVE
                    fi
                    DAEMON_TYPE="spi-pending"
                    RADIO_TYPE="spi"  # Mark as SPI mode needing native daemon

                    # Only create config.yaml if it doesn't exist (meshtasticd package provides it)
                    if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                        cat > "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'FALLBACK_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
FALLBACK_CONFIG
                        echo -e "  ${GREEN}✓ Created placeholder config.yaml${NC}"
                    fi

                    # User needs to install native meshtasticd manually
                    echo -e "  ${YELLOW}After installing meshtasticd, run 'meshanchor' to select your HAT${NC}"
                fi
            fi

            # Only configure SPI if native binary is installed
            if $NATIVE_INSTALLED; then
                ensure_meshtastic_cli
                MESHTASTICD_BIN=$(command -v meshtasticd)
                echo -e "  ${GREEN}✓ Binary at: ${MESHTASTICD_BIN}${NC}"

                # ── Step 1: Check SPI bus is enabled ──
                echo -e "  ${CYAN}Checking SPI bus...${NC}"
                SPI_ENABLED=false
                SPI_NEEDS_REBOOT=false

                if [[ -e /dev/spidev0.0 ]] || [[ -e /dev/spidev0.1 ]]; then
                    echo -e "  ${GREEN}✓ SPI bus active (/dev/spidev0.*)${NC}"
                    SPI_ENABLED=true
                else
                    # SPI device not present - check boot config
                    BOOT_CONFIG=""
                    if [[ -f /boot/firmware/config.txt ]]; then
                        BOOT_CONFIG="/boot/firmware/config.txt"
                    elif [[ -f /boot/config.txt ]]; then
                        BOOT_CONFIG="/boot/config.txt"
                    fi

                    if [[ -n "$BOOT_CONFIG" ]]; then
                        if grep -q "^dtparam=spi=on" "$BOOT_CONFIG" 2>/dev/null; then
                            echo -e "  ${YELLOW}⚠ SPI enabled in config but device not loaded${NC}"
                            echo -e "  ${YELLOW}  A reboot is required to activate SPI${NC}"
                            SPI_NEEDS_REBOOT=true
                        else
                            echo -e "  ${YELLOW}⚠ SPI not enabled in ${BOOT_CONFIG}${NC}"
                            echo -e "  ${CYAN}  Enabling SPI...${NC}"

                            # Enable SPI in boot config
                            if grep -q "^#dtparam=spi=on" "$BOOT_CONFIG" 2>/dev/null; then
                                # Uncomment existing line
                                sed -i 's/^#dtparam=spi=on/dtparam=spi=on/' "$BOOT_CONFIG"
                            else
                                # Add to [all] section or end of file
                                echo "" >> "$BOOT_CONFIG"
                                echo "# SPI enabled by MeshAnchor for LoRa HAT" >> "$BOOT_CONFIG"
                                echo "dtparam=spi=on" >> "$BOOT_CONFIG"
                            fi
                            echo -e "  ${GREEN}✓ SPI enabled in ${BOOT_CONFIG}${NC}"
                            SPI_NEEDS_REBOOT=true
                        fi
                    else
                        echo -e "  ${YELLOW}⚠ Cannot find boot config to enable SPI${NC}"
                        echo -e "  ${YELLOW}  Run: sudo raspi-config → Interface Options → SPI${NC}"
                    fi

                    if $SPI_NEEDS_REBOOT; then
                        echo ""
                        echo -e "  ${YELLOW}╔════════════════════════════════════════════════════╗${NC}"
                        echo -e "  ${YELLOW}║  REBOOT REQUIRED to activate SPI bus              ║${NC}"
                        echo -e "  ${YELLOW}║  After reboot, re-run this installer to continue  ║${NC}"
                        echo -e "  ${YELLOW}╚════════════════════════════════════════════════════╝${NC}"
                        echo ""
                        echo -e "  ${CYAN}Run: sudo reboot${NC}"
                        echo -e "  ${CYAN}Then: sudo bash /opt/meshanchor/scripts/install_noc.sh${NC}"
                        echo ""

                        # Still create minimal config and service so re-run picks up where we left off
                        if [[ ! -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                            cat > "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'REBOOT_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
REBOOT_CONFIG
                        fi
                        DAEMON_TYPE="spi-reboot-needed"
                        # Skip HAT selection and service start until after reboot
                        SPI_ENABLED=false
                    fi
                fi

                # ── Step 2: HAT selection (only if SPI is active) ──
                if $SPI_ENABLED; then
                    echo -e "  ${CYAN}Selecting SPI HAT configuration...${NC}"

                    AVAIL_DIR="$MESHTASTICD_CONFIG_DIR/available.d"
                    HAT_SELECTED=false

                    # Check if a HAT config is already in config.d/
                    EXISTING_HAT=""
                    if [[ -d "$MESHTASTICD_CONFIG_DIR/config.d" ]]; then
                        EXISTING_HAT=$(first_radio_overlay "$MESHTASTICD_CONFIG_DIR/config.d")
                    fi

                    if [[ -n "$EXISTING_HAT" ]]; then
                        HAT_NAME=$(basename "$EXISTING_HAT")
                        echo -e "  ${GREEN}✓ HAT config already active: ${HAT_NAME}${NC}"
                        HAT_SELECTED=true
                    elif [[ -d "$AVAIL_DIR" ]] && ls -1 "$AVAIL_DIR/"*.yaml &>/dev/null; then
                        # Build HAT menu from available.d/ — SPI templates only
                        declare -a HAT_OPTIONS=()
                        declare -A HAT_TAG_MAP=()
                        while IFS= read -r hat_file; do
                            # meshtasticd-driven radios: Pi HATs AND CH341 USB sticks
                            # (a detected CH341 lands here; hiding its overlays was a
                            # regression — reader pair, 2026-09-30). Skip display/ignored.
                            case "$(classify_template "$hat_file")" in spi|usb) ;; *) continue ;; esac
                            hat_base=$(basename "$hat_file" .yaml)
                            hat_desc=$(get_template_description "$hat_file")
                            # Sanitize tag: prefix if starts with '-' (whiptail flag confusion)
                            tag="$hat_base"
                            [[ "$tag" == -* ]] && tag="f:$tag"
                            HAT_TAG_MAP["$tag"]="$hat_base"
                            HAT_OPTIONS+=("$tag" "$hat_desc")
                        done < <(ls -1 "$AVAIL_DIR/"*.yaml 2>/dev/null | sort)

                        if [[ ${#HAT_OPTIONS[@]} -gt 0 ]]; then
                            HAT_COUNT=$((${#HAT_OPTIONS[@]} / 2))
                            SELECTED_HAT=""

                            if command -v whiptail &>/dev/null; then
                                MENU_H=$((HAT_COUNT + 7))
                                [[ $MENU_H -lt 12 ]] && MENU_H=12
                                [[ $MENU_H -gt 22 ]] && MENU_H=22
                                # Cap list-height to available dialog space
                                LIST_H=$((MENU_H - 8))
                                [[ $LIST_H -gt $HAT_COUNT ]] && LIST_H=$HAT_COUNT
                                [[ $LIST_H -lt 1 ]] && LIST_H=$HAT_COUNT

                                flush_terminal_input
                                SELECTED_HAT=$(whiptail --title "SPI HAT Selection" \
                                    --menu \
                                    "Which LoRa HAT is connected to this Pi?\n\nConfigs from: ${AVAIL_DIR}/" \
                                    $MENU_H 70 $LIST_H \
                                    -- \
                                    "${HAT_OPTIONS[@]}" \
                                    3>&1 1>&2 2>&3) || SELECTED_HAT=""

                                # Resolve tag back to original filename stem
                                if [[ -n "$SELECTED_HAT" ]] && [[ -n "${HAT_TAG_MAP[$SELECTED_HAT]+x}" ]]; then
                                    SELECTED_HAT="${HAT_TAG_MAP[$SELECTED_HAT]}"
                                fi
                            fi

                            # Fallback: text menu (if whiptail unavailable or failed)
                            if [[ -z "$SELECTED_HAT" ]]; then
                                if command -v whiptail &>/dev/null; then
                                    echo -e "  ${YELLOW}Dialog failed or cancelled — trying text menu...${NC}" >&2
                                fi
                                echo "" >&2
                                echo -e "  ${BOLD}Select your SPI HAT:${NC}" >&2
                                i=1
                                for ((idx=0; idx<${#HAT_OPTIONS[@]}; idx+=2)); do
                                    echo "    $i) ${HAT_OPTIONS[$((idx+1))]}" >&2
                                    ((i++))
                                done
                                echo "" >&2
                                read -rp "  Select [1-${HAT_COUNT}]: " hat_choice || true
                                if [[ "$hat_choice" =~ ^[0-9]+$ ]] && [[ "$hat_choice" -ge 1 ]] && [[ "$hat_choice" -le "$HAT_COUNT" ]]; then
                                    idx=$(( (hat_choice - 1) * 2 ))
                                    sel_tag="${HAT_OPTIONS[$idx]}"
                                    SELECTED_HAT="${HAT_TAG_MAP[$sel_tag]:-${sel_tag#f:}}"
                                fi
                            fi

                            if [[ -n "$SELECTED_HAT" ]]; then
                                # Activate the selected HAT config into config.d/ — sanitized (#58)
                                if install_hat_overlay "$AVAIL_DIR/${SELECTED_HAT}.yaml" "$MESHTASTICD_CONFIG_DIR/config.d"; then
                                    echo -e "  ${GREEN}✓ HAT config installed: ${SELECTED_HAT}.yaml${NC}"
                                    HAT_SELECTED=true
                                fi
                            else
                                echo -e "  ${YELLOW}⚠ No HAT selected - meshtasticd may not start correctly${NC}"
                                echo -e "  ${YELLOW}  Fix: sudo python3 $INSTALL_DIR/scripts/sanitize_overlay.py /etc/meshtasticd/available.d/<your-hat>.yaml /etc/meshtasticd/config.d/${NC}"
                            fi
                        else
                            echo -e "  ${YELLOW}⚠ No SPI HAT templates found (all templates are USB/display)${NC}"
                            echo -e "  ${YELLOW}  Fix: sudo python3 $INSTALL_DIR/scripts/sanitize_overlay.py /etc/meshtasticd/available.d/<your-hat>.yaml /etc/meshtasticd/config.d/${NC}"
                        fi
                    else
                        echo -e "  ${YELLOW}⚠ No HAT templates found in ${AVAIL_DIR}/${NC}"
                        echo -e "  ${YELLOW}  Templates are provided by the meshtasticd package${NC}"
                        echo -e "  ${YELLOW}  Create config manually in /etc/meshtasticd/config.d/${NC}"
                    fi

                    # ── Step 3: Verify config.yaml exists (meshtasticd package provides it) ──
                    if [[ -f "$MESHTASTICD_CONFIG_DIR/config.yaml" ]]; then
                        if grep -q "Webserver:" "$MESHTASTICD_CONFIG_DIR/config.yaml" 2>/dev/null; then
                            echo -e "  ${GREEN}✓ config.yaml valid (Webserver section present)${NC}"
                        else
                            echo -e "  ${YELLOW}⚠ config.yaml missing Webserver section - adding${NC}"
                            cat >> "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'ADD_WEBSERVER'

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web
ADD_WEBSERVER
                            echo -e "  ${GREEN}✓ Added Webserver section to config.yaml${NC}"
                        fi
                    else
                        echo -e "  ${CYAN}Creating fallback config.yaml...${NC}"
                        cat > "$MESHTASTICD_CONFIG_DIR/config.yaml" << 'SPI_CONFIG'
---
Lora:
  # auto: meshtasticd finds a CH341 USB stick or a HAT+ EEPROM itself, and
  # EXITS loudly ("autoconf: Could not locate any devices") when it finds
  # none. A hardware overlay in config.d/ (TUI > Hardware Config) sets
  # Module and wins. Never leave Module unset: meshtasticd then runs a
  # SIMULATED radio and says nothing (measured 2026-09-30, --output-yaml).
  Module: auto

Logging:
  LogLevel: info

Webserver:
  Port: 9443
  RootPath: /usr/share/meshtasticd/web

General:
  MaxNodes: 200
  MaxMessageQueue: 100
  ConfigDirectory: /etc/meshtasticd/config.d/
  AvailableDirectory: /etc/meshtasticd/available.d/
SPI_CONFIG
                        echo -e "  ${GREEN}✓ Created config.yaml${NC}"
                    fi

                    # ── Step 4: The systemd service ──
                    if settle_meshtasticd_unit; then

                    # ── Step 5: Start meshtasticd ──
                    echo -e "  ${CYAN}Starting meshtasticd...${NC}"
                    # || true: under set -e a radio that does not start would end the
                    # whole install here, silently. Step 6 looks and says it.
                    systemctl enable meshtasticd 2>/dev/null || true
                    systemctl restart meshtasticd || true

                    # ── Step 6: Verify service is running ──
                    echo -e "  ${CYAN}Verifying meshtasticd...${NC}"
                    sleep 3  # Give it time to start

                    if systemctl is-active --quiet meshtasticd; then
                        echo -e "  ${GREEN}✓ meshtasticd is running${NC}"

                        # Check TCP port 4403
                        SPI_VERIFY_OK=false
                        for attempt in 1 2 3; do
                            if timeout 2 bash -c "echo >/dev/tcp/localhost/4403" 2>/dev/null; then
                                echo -e "  ${GREEN}✓ TCP port 4403 responding${NC}"
                                SPI_VERIFY_OK=true
                                break
                            fi
                            sleep 2
                        done

                        if ! $SPI_VERIFY_OK; then
                            echo -e "  ${YELLOW}⚠ Port 4403 not responding yet (may need more time)${NC}"
                            echo -e "  ${YELLOW}  Check: sudo journalctl -u meshtasticd -f${NC}"
                        fi

                        # Web client on port 9443 (HTTPS)
                        echo -e "  ${GREEN}✓ Web client available on port 9443${NC}"
                    else
                        echo -e "  ${RED}✗ meshtasticd failed to start${NC}"
                        echo -e "  ${YELLOW}  Check logs: sudo journalctl -u meshtasticd --no-pager -n 20${NC}"
                        if ! $HAT_SELECTED; then
                            echo -e "  ${YELLOW}  Likely cause: No HAT config in /etc/meshtasticd/config.d/${NC}"
                        fi
                    fi

                    fi
                    DAEMON_TYPE="native"
                else
                    # SPI not enabled / needs reboot - service not started
                    DAEMON_TYPE=${DAEMON_TYPE:-"spi-pending"}
                fi
            fi
            ;;

        usb)
            # A standalone USB Meshtastic node runs its own firmware.
            # meshtasticd has no serial-radio mode (no `Serial:` key), so no
            # meshtasticd, no overlay and no unit are installed for it — the
            # CLI talks to the node directly (B7 phase 2, 2026-09-30; the
            # orchestrator already treats `usb-direct` as "meshtasticd not
            # required"). An existing meshtasticd install is left untouched.
            echo -e "  ${CYAN}Installing for a USB Meshtastic node...${NC}"

            if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q meshtastic paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                exit 1
            fi
            echo -e "  ${GREEN}✓ Python meshtastic CLI installed${NC}"

            USB_DEV=$(get_usb_device)
            if [[ -n "$USB_DEV" ]]; then
                echo -e "  ${GREEN}  USB device: $USB_DEV${NC}"
            fi
            echo -e "  ${CYAN}  meshtasticd is not used for a USB node (it cannot drive one).${NC}"
            echo -e "  ${CYAN}  Reach the node with: meshtastic --port ${USB_DEV:-/dev/ttyACM0} --info${NC}"
            echo -e "  ${CYAN}  A CH341 USB LoRa stick (MeshToad, MeshStick) is different: re-run${NC}"
            echo -e "  ${CYAN}  and choose the meshtasticd radio option.${NC}"
            DAEMON_TYPE="usb-direct"
            ;;

        none)
            echo -e "  ${YELLOW}⚠ No radio detected${NC}"
            echo -e "  ${YELLOW}  Installing Python meshtastic CLI tools${NC}"

            if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q meshtastic paho-mqtt 'cryptography>=50.0.1,<51' 'pyopenssl>=26.4.0'; then
                echo -e "  ${RED}✗ meshtastic CLI install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
                exit 1
            fi

            # Check if native meshtasticd is available
            if command -v meshtasticd &> /dev/null; then
                MESHTASTICD_BIN=$(command -v meshtasticd)
                echo -e "  ${GREEN}✓ Native meshtasticd available: ${MESHTASTICD_BIN}${NC}"
                echo -e "  ${YELLOW}  Configure hardware in /etc/meshtasticd/config.d/${NC}"

                settle_meshtasticd_unit || true     # it said so; the rest goes on

                DAEMON_TYPE="native"
            else
                echo -e "  ${YELLOW}  Connect USB radio or configure SPI HAT${NC}"

                # Don't overwrite a working service with a placeholder
                if systemctl show meshtasticd --property=ExecStart 2>/dev/null | grep -q meshtasticd; then
                    echo -e "  ${GREEN}✓ Existing meshtasticd service is valid — keeping it${NC}"
                    DAEMON_TYPE="native"
                else
                    cat > /etc/systemd/system/meshtasticd.service << 'NO_RADIO_SERVICE'
[Unit]
Description=Meshtastic (No Radio Configured)
Documentation=https://meshtastic.org

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/echo "No radio detected. Connect USB radio or configure SPI HAT, then run: meshanchor"

[Install]
WantedBy=multi-user.target
NO_RADIO_SERVICE

                    DAEMON_TYPE="placeholder"
                fi
            fi
            ;;
    esac

    systemctl daemon-reload

    if $MESHTASTICD_UNIT_OK; then
        echo -e "  ${GREEN}✓ meshtasticd installed (${DAEMON_TYPE})${NC}"
    else
        echo -e "  ${RED}✗ meshtasticd is installed, but its service was NOT set up (reason above)${NC}" >&2
    fi
    echo -e "  ${GREEN}✓ Config directory: $MESHTASTICD_CONFIG_DIR${NC}"
else
    echo -e "${CYAN}[3/8] Skipping meshtasticd...${NC}"
    echo -e "  ${YELLOW}⊘ Skipped${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Install Reticulum (RNS)
# ─────────────────────────────────────────────────────────────────
if $INSTALL_RNS; then
    echo -e "${CYAN}[4/8] Installing Reticulum (RNS)...${NC}"

    # Install pipx (needed for NomadNet install via menu) — non-fatal.
    if ! command -v pipx &>/dev/null; then
        echo "  Installing pipx..."
        mf_apt_install pipx \
            || echo -e "  ${YELLOW}⚠ pipx install failed (NomadNet menu install may not work)${NC}" >&2
    fi

    # The pinned RNS/LXMF forks and their crypto pins, from the one list that
    # names them. A bare `rns` here put stock over the fork (2026-12-26).
    if ! mf_pip_install python3 $PIP_ARGS --ignore-installed -q -r "$MF_SCRIPT_DIR/../requirements/rns.txt"; then
        echo -e "  ${RED}✗ RNS/LXMF fork install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
        exit 1
    fi

    # Post-install fork-pin gate: confirm rns/lxmf match the MF-FORK-PIN in
    # requirements/rns.txt (run against system python3, where rnsd reads them).
    # A box may intentionally lag, so this WARNs rather than aborting — but it
    # records drift in the transcript instead of letting a silent fork-fetch
    # failure pass as success.
    if python3 "$INSTALL_DIR/scripts/rns_version_check.py" >/dev/null 2>&1; then
        echo -e "  ${GREEN}✓ RNS/LXMF versions match the fork pin${NC}"
    else
        echo -e "  ${YELLOW}⚠ RNS/LXMF drifted from requirements/rns.txt — check: python3 scripts/rns_version_check.py${NC}" >&2
    fi

    # Create /etc/reticulum directory structure
    # RNS stores data in a 'storage' subdirectory of its config directory.
    # When using system-wide config (/etc/reticulum/config), rnsd needs
    # the storage directory to exist with proper permissions.
    # Subdirectories required by RNS:
    #   ratchets/  - Identity.persist_job() key ratcheting
    #   resources/ - Reticulum.__init__() resource storage
    #   interfaces/ - Custom RNS interface plugins (operator-managed)
    echo "  Creating /etc/reticulum/ structure..."
    # shellcheck source=lib/unit_render.sh
    . "$MF_SCRIPT_DIR/lib/unit_render.sh"
    ma_make_rns_dirs /etc/reticulum

    # Deploy reticulum config — template if none exists, validate if it does
    if [[ ! -f /etc/reticulum/config ]]; then
        if [[ -f "$INSTALL_DIR/templates/reticulum.conf" ]]; then
            cp "$INSTALL_DIR/templates/reticulum.conf" /etc/reticulum/config
            chmod 644 /etc/reticulum/config
            echo -e "  ${GREEN}✓ RNS config deployed (share_instance=Yes)${NC}"
        else
            echo -e "  ${YELLOW}⚠ No config template found — rnsd will create default${NC}"
        fi
    else
        # Existing config — validate share_instance is enabled
        # Without this, rnsd runs but port 37428 never binds
        if grep -q '^\s*share_instance\s*=\s*[Yy]es' /etc/reticulum/config 2>/dev/null || \
           grep -q '^\s*share_instance\s*=\s*[Tt]rue' /etc/reticulum/config 2>/dev/null; then
            echo -e "  Existing config preserved (share_instance=Yes)"
        else
            echo -e "  ${YELLOW}⚠ Existing config has share_instance disabled${NC}"
            if grep -q '^\s*share_instance' /etc/reticulum/config 2>/dev/null; then
                sed -i 's/^\(\s*\)share_instance\s*=.*/\1share_instance = Yes/' /etc/reticulum/config
            elif grep -q '^\[reticulum\]' /etc/reticulum/config 2>/dev/null; then
                sed -i '/^\[reticulum\]/a\  share_instance = Yes' /etc/reticulum/config
            fi
            echo -e "  ${GREEN}✓ Fixed: share_instance = Yes${NC}"
        fi
    fi

    # Create systemd service (deploy from template or create inline)
    echo "  Setting up rnsd systemd service..."

    # Find rnsd binary — prefer venv (has all dependencies)
    if [[ -x "$VENV_DIR/bin/rnsd" ]]; then
        RNSD_BIN="$VENV_DIR/bin/rnsd"
    else
        RNSD_BIN=$(command -v rnsd 2>/dev/null || echo "/usr/local/bin/rnsd")
    fi

    RNSD_USER="$(ma_resolve_unit_user "" 2>/dev/null || true)"
    rnsd_unit=/etc/systemd/system/rnsd.service
    rnsd_rc=0
    ma_install_rnsd_unit "$rnsd_unit" "$RNSD_BIN" "$RNSD_USER" || rnsd_rc=$?
    if [[ $rnsd_rc -eq 0 ]]; then
        rnsd_state=made
        echo -e "  ${GREEN}✓ rnsd.service made (runs as ${RNSD_USER})${NC}"
        # Radio access, and an RNS tree that user can write in, before it starts
        for g in dialout plugdev; do
            getent group "$g" >/dev/null || continue
            usermod -aG "$g" "$RNSD_USER" \
                || echo -e "  ${YELLOW}⚠ ${RNSD_USER} was not added to ${g}: a USB radio may not open${NC}" >&2
        done
        python3 "$MF_SCRIPT_DIR/fleet_foundation.py" apply --user "$RNSD_USER" || true
        if ! ma_rns_tree_is_for "$RNSD_USER" /etc/reticulum; then
            echo -e "  ${YELLOW}⚠ /etc/reticulum was not handed to ${RNSD_USER} (see above): rnsd may not start, or keep a log${NC}" >&2
        fi
    elif [[ $rnsd_rc -eq 3 && -s "$rnsd_unit" ]]; then
        rnsd_state=kept
        rnsd_as="$(_ma_unit_user "$rnsd_unit")"
        echo "  rnsd.service is already here: kept as it is"
        if [[ "$rnsd_as" == "root" || "$rnsd_as" == "0" ]]; then
            echo -e "  ${YELLOW}⚠ rnsd runs as root. This installer does not change that.${NC}" >&2
        fi
    elif [[ $rnsd_rc -eq 3 ]]; then
        rnsd_state=none
        echo -e "  ${YELLOW}⚠ rnsd.service is masked or empty: left that way${NC}" >&2
    else
        rnsd_state=none
        echo -e "  ${RED}✗ rnsd.service was NOT made (reason above)${NC}" >&2
    fi

    # IPv6-DAD wait drop-in: without it AutoInterface binds a still-`tentative`
    # fe80 at boot and rnsd exits 255. Same template update.sh deploys, so a
    # fresh box is born with it (ported from MeshForge fb140f58, 2026-09-26).
    if [[ -f "$INSTALL_DIR/templates/systemd/rnsd.service.d/10-wait-for-ipv6-ll.conf" ]]; then
        mkdir -p /etc/systemd/system/rnsd.service.d
        sed "s#/opt/meshanchor/#${INSTALL_DIR}/#g" \
            < "$INSTALL_DIR/templates/systemd/rnsd.service.d/10-wait-for-ipv6-ll.conf" \
            > /etc/systemd/system/rnsd.service.d/10-wait-for-ipv6-ll.conf
    fi

    # Also deploy user-level service template for non-root setups
    #
    # Ported from MeshForge 2026-09-10 (lead repo, 7916d12d). $SUDO_USER and
    # $USER are ADVISORY — a root cron or systemd unit sets NEITHER, and
    # `eval echo "~"` then expands to the invoking user's home, so the units
    # land under the wrong account while this still prints "✓ deployed".
    # Fall back to the real uid; when that yields no operator (root with no
    # sudo context) SKIP the block loudly rather than deploy somewhere.
    # One resolver for user AND system units (unit_render.sh; #151 review F6).
    REAL_USER="$(ma_resolve_unit_user "" 2>/dev/null || true)"
    if [[ -z "$REAL_USER" || "$REAL_USER" == "root" ]]; then
        echo -e "  ${YELLOW}⚠ No operator login resolved (SUDO_USER='$SUDO_USER' USER='$USER') — skipping user-service deployment${NC}"
        REAL_USER=""
    fi
    REAL_HOME=$(eval echo "~${REAL_USER}")
    USER_SYSTEMD_DIR="${REAL_HOME}/.config/systemd/user"
    if [[ -n "$REAL_USER" && -d "$INSTALL_DIR/templates/systemd" ]]; then
        mkdir -p "$USER_SYSTEMD_DIR"
        cp "$INSTALL_DIR/templates/systemd/rnsd-user.service" "$USER_SYSTEMD_DIR/rnsd.service" 2>/dev/null || true
        if [[ -f "$INSTALL_DIR/templates/systemd/nomadnet-user.service" ]]; then
            # One rule with update.sh + the TUI (utils.user_unit_templates): a
            # template its installer RENDERS is never copied raw (2026-10-21).
            # A plan that cannot run copies nothing.
            uut_rc=0
            uut_plan="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$INSTALL_DIR/src" timeout 30 python3 -m utils.user_unit_templates plan \
                    "$INSTALL_DIR/templates/systemd" "$USER_SYSTEMD_DIR" 2>&1)" || uut_rc=$?
            uut_copy="$(printf '%s\n' "$uut_plan" | awk -F'\t' '$1=="copy" && $3=="nomadnet.service" {print "yes"; exit}')"
            uut_why="$(printf '%s\n' "$uut_plan" | awk -F'\t' '$1=="skip" && $2=="nomadnet.service" {print $4; exit}')"
            if [[ $uut_rc -ne 0 ]]; then
                echo -e "  ${YELLOW}⚠ nomadnet.service: not copied — user-unit plan failed (rc=$uut_rc): ${uut_plan:0:160}${NC}"
            elif [[ "$uut_copy" == "yes" ]]; then
                cp "$INSTALL_DIR/templates/systemd/nomadnet-user.service" "$USER_SYSTEMD_DIR/nomadnet.service" 2>/dev/null || true
            else
                echo -e "  ${YELLOW}↷ nomadnet.service: not copied — ${uut_why:-no copy step in the plan}${NC}"
            fi
        fi
        chown -R "${REAL_USER}:" "$USER_SYSTEMD_DIR" 2>/dev/null || true
        echo -e "  ${GREEN}✓ User service templates deployed to ${USER_SYSTEMD_DIR}${NC}"
    fi

    systemctl daemon-reload
    # rnsd: a service that was here keeps its on/off too; only a new one is enabled
    if [[ "$rnsd_state" == "made" ]]; then
        systemctl enable rnsd 2>/dev/null || true
    elif [[ "$rnsd_state" == "kept" ]] && ! systemctl is-enabled --quiet rnsd 2>/dev/null; then
        rnsd_state=off
        echo "  rnsd is not enabled on this box: left that way, not started"
    fi
    if [[ "$rnsd_state" == "made" || "$rnsd_state" == "kept" ]]; then
        systemctl start rnsd 2>/dev/null || true
        # Confirm rnsd actually came up instead of echoing "started" unconditionally
        # (the rnsd gap — meshtasticd/meshanchor-map/meshanchor-daemon already verify
        # is-active). A wedged rnsd here is the common Issue-#24 / missing-meshtastic
        # case; surface it loudly.
        sleep 2
        if mf_systemctl_confirm rnsd; then
            echo -e "  ${GREEN}✓ rnsd enabled and active${NC}"
        else
            echo -e "  ${YELLOW}⚠ rnsd enabled but NOT active — see the journalctl hint above.${NC}" >&2
            echo -e "  ${YELLOW}  Common cause: meshtastic not importable by rnsd's user (Issue #24).${NC}" >&2
        fi
        echo -e "  ${GREEN}✓ Reticulum installed${NC}"
    else
        echo -e "  ${YELLOW}⚠ Reticulum installed, but no rnsd was started (reason above)${NC}" >&2
    fi
else
    echo -e "${CYAN}[4/8] Skipping Reticulum...${NC}"
    echo -e "  ${YELLOW}⊘ Skipped${NC}"
fi

# ─────────────────────────────────────────────────────────────────
# Install/Update MeshAnchor
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[5/8] Installing MeshAnchor...${NC}"

# Clone/update via the shared helper — honors an optional MESHANCHOR_REF pin
# (unresolvable pin hard-fails) and records the resolved HEAD for provenance.
if ! mf_git_sync "https://github.com/Nursedude/meshanchor.git" "$INSTALL_DIR"; then
    echo -e "  ${RED}✗ MeshAnchor source sync failed (MESHANCHOR_REF unresolvable?)${NC}" >&2
    exit 1
fi
cd "$INSTALL_DIR"

echo -e "  ${GREEN}✓ MeshAnchor source ready${NC}"
# The MeshCore udev rule (scripts/99-meshcore.rules) is NOT installed by
# default: it matches generic CP210x/CH340/ESP32-S3 USB serial chips, so on a
# box with a Meshtastic node or an RNode it would claim the wrong device
# (review 2026-10-18 F2). Pin it to your radio's serial before installing.
echo -e "  ${CYAN}ℹ /dev/ttyMeshCore is optional — scripts/99-meshcore.rules explains how to pin it to your radio${NC}"

# ─────────────────────────────────────────────────────────────────
# Python dependencies
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[6/8] Installing Python dependencies...${NC}"

# Use virtual environment
if [[ ! -d "$VENV_DIR" ]]; then
    python3 -m venv "$VENV_DIR" --system-site-packages
fi

VENV_PY="$VENV_DIR/bin/python"
mf_ensure_pip "$VENV_PY" || { echo -e "  ${RED}✗ pip unavailable in venv${NC}" >&2; exit 1; }
if ! mf_pip_install "$VENV_PY" -q --timeout 60 --upgrade pip; then
    echo -e "  ${RED}✗ venv pip self-upgrade failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi
if ! mf_pip_install "$VENV_PY" -q --timeout 60 -r requirements.txt; then
    echo -e "  ${RED}✗ Python dependency install failed (see ${MF_INSTALL_LOG:-console})${NC}" >&2
    exit 1
fi
if mf_verify_import "$VENV_PY" rich; then
    echo -e "  ${GREEN}✓ Python dependencies installed${NC}"
else
    echo -e "  ${RED}✗ deps installed but 'rich' not importable in venv${NC}" >&2
    exit 1
fi

# ─────────────────────────────────────────────────────────────────
# Create NOC configuration
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[7/8] Configuring NOC mode...${NC}"

# Determine mode based on what we installed
NOC_MODE="local"
if ! $INSTALL_MESHTASTICD; then
    NOC_MODE="client"
fi

# Set defaults if not set earlier
DAEMON_TYPE=${DAEMON_TYPE:-"python"}
RADIO_TYPE=${RADIO_TYPE:-"unknown"}
USB_DEV=${USB_DEV:-$(get_usb_device)}

# Create config directory
CONFIG_DIR="/etc/meshanchor"
mkdir -p "$CONFIG_DIR"

# Create comprehensive NOC config
cat > "$CONFIG_DIR/noc.yaml" << NOC_CONFIG
# MeshAnchor NOC Configuration
# Generated by install_noc.sh on $(date)
# Architecture: $ARCH

noc:
  mode: "$NOC_MODE"  # local | client | remote-only
  version: "1.0.0"

  # Radio configuration
  radio:
    type: "$RADIO_TYPE"        # spi | usb | none
    daemon: "$DAEMON_TYPE"     # native | python
    device: "$USB_DEV"         # USB device path (if applicable)
    config_dir: "$MESHTASTICD_CONFIG_DIR"

  # Service management
  services:
    meshtasticd:
      managed: $INSTALL_MESHTASTICD
      auto_start: $INSTALL_MESHTASTICD
      daemon_type: "$DAEMON_TYPE"
      port: 4403

    rnsd:
      managed: $INSTALL_RNS
      auto_start: $INSTALL_RNS

  # Startup behavior
  startup:
    auto_start_services: true
    health_check_interval: 30
    restart_on_failure: true
    max_restart_attempts: 3

  # Paths
  paths:
    install_dir: "$INSTALL_DIR"
    venv_dir: "$VENV_DIR"
    meshtasticd_config: "$MESHTASTICD_CONFIG_DIR"
    meshanchor_config: "$CONFIG_DIR"
NOC_CONFIG

echo -e "  ${GREEN}✓ NOC mode: $NOC_MODE${NC}"
echo -e "  ${GREEN}✓ Radio type: $RADIO_TYPE${NC}"
echo -e "  ${GREEN}✓ Daemon type: $DAEMON_TYPE${NC}"

# ─────────────────────────────────────────────────────────────────
# Create system commands and services
# ─────────────────────────────────────────────────────────────────
echo -e "${CYAN}[8/8] Creating system integration...${NC}"

# Main command
# SYMLINK, not a generated copy (ported from MeshForge e25ee21d, 2026-09-20):
# this heredoc froze the installed command at install time, and its
# privileged `venv/bin/python` wrote root-owned __pycache__ into the repo on
# every run. scripts/meshanchor-launcher.sh now owns this logic — venv
# selection, PYTHONPYCACHEPREFIX and all — and a symlink tracks it.
# ⚠️ Never restore a heredoc here: `cat >` FOLLOWS a symlink and would write
# through into the repo script.
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor

# The five other commands — SYMLINKS to the launcher, dispatched on basename
# (2026-09-20). They were heredocs here until then: frozen at install time,
# and the -noc one ran a privileged venv python with no pycache prefix.
# ⚠️ Never restore a heredoc: `cat >`/mf_write_stdin FOLLOW a symlink and
# would write through into the repo script. TestPrivilegedPycachePrefix pins
# all six lines. `meshanchor-map` is the map SERVER control (port 5000), which the
# launcher routes to `mapserver`, not to its coverage-map `map` subcommand.
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor-noc
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor-lora
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor-status
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor-web
ln -sfn /opt/meshanchor/scripts/meshanchor-launcher.sh /usr/local/bin/meshanchor-map

# An older install ran these services as root (SEC-3): convert before
# the new units land, or they start over files root owns.
if [[ -f "$INSTALL_DIR/scripts/lib/unit_render.sh" ]]; then
    # shellcheck source=lib/unit_render.sh
    . "$INSTALL_DIR/scripts/lib/unit_render.sh"
    _ma_rc=0
    ma_drop_root_units /etc/systemd/system "${MA_OPERATOR_UNITS[@]}" || _ma_rc=$?
    if [[ $_ma_rc -eq 2 ]]; then
        echo -e "  ${RED}✗ an installed MeshAnchor service still runs as root (reason above); fix it and re-run${NC}"
        exit 1
    fi
fi

# Install MeshAnchor Map Server systemd service
if [[ -f "$INSTALL_DIR/scripts/meshanchor-map.service" ]]; then
    # Rendered for THIS host's operator — the shipped unit carries
    # __MESHANCHOR_USER__/__MESHANCHOR_HOME__ placeholders (#151 item 1).
    # shellcheck source=lib/unit_render.sh
    . "$INSTALL_DIR/scripts/lib/unit_render.sh"
    if _u="$(ma_resolve_unit_user /etc/systemd/system/meshanchor-map.service)" \
            && ma_render_unit "$INSTALL_DIR/scripts/meshanchor-map.service" /etc/systemd/system/meshanchor-map.service "$_u"; then
        echo -e "  ${GREEN}✓ meshanchor-map.service installed (operator: $_u)${NC}"
    else
        echo -e "  ${RED}✗ meshanchor-map.service NOT installed — no operator login resolved; re-run as: sudo bash scripts/install_noc.sh (or set MESHANCHOR_OPERATOR=<user>)${NC}"
    fi
else
    echo -e "  ${RED}✗ meshanchor-map.service NOT installed — $INSTALL_DIR/scripts/meshanchor-map.service is missing; re-run the installer from a full checkout${NC}"
fi

# Install MeshAnchor Daemon systemd service (headless NOC services: gateway bridge,
# node tracker, MQTT subscriber — feeds /api/status when no TUI is running).
if [[ -f "$INSTALL_DIR/scripts/meshanchor-daemon.service" ]]; then
    # Rendered for THIS host's operator — the shipped unit carries
    # __MESHANCHOR_USER__/__MESHANCHOR_HOME__ placeholders (#151 item 1).
    # shellcheck source=lib/unit_render.sh
    . "$INSTALL_DIR/scripts/lib/unit_render.sh"
    if _u="$(ma_resolve_unit_user /etc/systemd/system/meshanchor-daemon.service)" \
            && ma_render_unit "$INSTALL_DIR/scripts/meshanchor-daemon.service" /etc/systemd/system/meshanchor-daemon.service "$_u"; then
        ma_grant_dialout "$_u" \
            || echo -e "  ${YELLOW}⚠ could not add $_u to dialout — a USB serial radio will not open; run: sudo usermod -aG dialout $_u${NC}"
        echo -e "  ${GREEN}✓ meshanchor-daemon.service installed (operator: $_u)${NC}"
    else
        echo -e "  ${RED}✗ meshanchor-daemon.service NOT installed — no operator login resolved; re-run as: sudo bash scripts/install_noc.sh (or set MESHANCHOR_OPERATOR=<user>)${NC}"
    fi
else
    echo -e "  ${RED}✗ meshanchor-daemon.service NOT installed — $INSTALL_DIR/scripts/meshanchor-daemon.service is missing; re-run the installer from a full checkout${NC}"
fi

# Update systemd service to use orchestrator
# Start order: meshtasticd -> rnsd -> meshanchor
cat > /etc/systemd/system/meshanchor.service << 'MESHANCHOR_SERVICE'
[Unit]
Description=MeshAnchor Mesh Network Operations Center
Documentation=https://github.com/Nursedude/meshanchor
After=network.target meshtasticd.service rnsd.service
Wants=meshtasticd.service rnsd.service

[Service]
Type=simple
User=root
WorkingDirectory=/opt/meshanchor/src
# Orchestrator manages meshtasticd and rnsd (graceful: stay up even if services missing)
ExecStart=/opt/meshanchor/venv/bin/python -m core.orchestrator --start --monitor --graceful
ExecStop=/opt/meshanchor/venv/bin/python -m core.orchestrator --stop
Restart=on-failure
RestartSec=10

Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
MESHANCHOR_SERVICE

systemctl daemon-reload

echo -e "  ${GREEN}✓ System integration complete${NC}"

# Radio hardware already detected and configured above (ask_radio_type + SPI/USB setup)

# ─────────────────────────────────────────────────────────────────
# Summary
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║         MeshAnchor NOC Installation Complete!              ║${NC}"
echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "${CYAN}Installed Components:${NC}"
if $INSTALL_MESHTASTICD; then
    case "$DAEMON_TYPE" in
        native)
            echo -e "  ${GREEN}✓${NC} meshtasticd (native SPI - running)"
            ;;
        native-usb)
            echo -e "  ${GREEN}✓${NC} meshtasticd (native USB serial - running)"
            ;;
        spi-reboot-needed)
            echo -e "  ${YELLOW}⚠${NC} meshtasticd installed (SPI enabled - REBOOT REQUIRED)"
            ;;
        spi-pending)
            echo -e "  ${YELLOW}⚠${NC} meshtasticd not available (native build required for SPI)"
            ;;
        usb-direct)
            echo -e "  ${GREEN}✓${NC} meshtastic CLI (USB radio - no daemon needed)"
            ;;
        placeholder)
            echo -e "  ${YELLOW}⚠${NC} meshtastic CLI (no radio configured yet)"
            ;;
        *)
            echo -e "  ${GREEN}✓${NC} meshtastic (Python CLI)"
            ;;
    esac
fi
if $INSTALL_RNS; then
    echo -e "  ${GREEN}✓${NC} Reticulum (RNS)"
fi
echo -e "  ${GREEN}✓${NC} MeshAnchor NOC"
echo -e "  ${GREEN}✓${NC} MeshAnchor Map Server (port 5000)"
echo ""
echo -e "${CYAN}Configuration:${NC}"
echo -e "  NOC Mode:    ${BOLD}$NOC_MODE${NC}"
echo -e "  Radio Type:  ${BOLD}$RADIO_TYPE${NC}"
echo -e "  Daemon:      ${BOLD}$DAEMON_TYPE${NC}"
if [[ -n "$USB_DEV" ]]; then
    echo -e "  USB Device:  ${BOLD}$USB_DEV${NC}"
fi
echo ""
echo -e "${CYAN}Config Files:${NC}"
echo "  /etc/meshanchor/noc.yaml           - MeshAnchor NOC config"
if $INSTALL_MESHTASTICD; then
    echo "  /etc/meshtasticd/config.yaml      - Meshtasticd config"
    echo "  /etc/meshtasticd/available.d/     - Radio templates"
    echo "  /etc/meshtasticd/config.d/        - Active configs"
fi
echo ""
echo -e "${CYAN}Commands:${NC}"
echo -e "  ${GREEN}meshanchor-status${NC}             - Quick system status (no sudo needed)"
echo -e "  ${GREEN}meshanchor-web${NC}                - Open radio web client (config)"
echo -e "  ${GREEN}meshanchor-map url${NC}            - Show NOC map URL (port 5000)"
echo -e "  ${GREEN}meshanchor-map status${NC}         - Check map server status"
echo -e "  ${GREEN}meshanchor${NC}                    - Launch interface wizard"
echo -e "  ${GREEN}meshanchor-noc --start${NC}        - Start NOC services"
echo -e "  ${GREEN}meshanchor-noc --status${NC}       - Check service status"
echo -e "  ${GREEN}meshanchor-noc --stop${NC}         - Stop NOC services"
echo ""
echo -e "${CYAN}Systemd Services:${NC}"
echo -e "  ${GREEN}sudo systemctl enable meshanchor${NC}       - Enable NOC on boot"
echo -e "  ${GREEN}sudo systemctl enable meshanchor-map${NC}   - Enable Map Server on boot"
echo -e "  ${GREEN}sudo systemctl start meshanchor-map${NC}    - Start Map Server now"
if $INSTALL_MESHTASTICD; then
    echo -e "  ${GREEN}sudo systemctl status meshtasticd${NC}     - Check meshtasticd"
fi
echo ""

# ─────────────────────────────────────────────────────────────────
# SPI Reboot Gate: If SPI was just enabled, stop here cleanly
# ─────────────────────────────────────────────────────────────────
if [[ "$DAEMON_TYPE" == "spi-reboot-needed" ]]; then
    echo ""
    echo -e "${YELLOW}╔═══════════════════════════════════════════════════════════╗${NC}"
    echo -e "${YELLOW}║  NEXT STEPS                                               ║${NC}"
    echo -e "${YELLOW}╠═══════════════════════════════════════════════════════════╣${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  1. Reboot now:                                           ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}sudo reboot now${NC}${YELLOW}                                       ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  2. When back, complete SPI setup:                        ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}cd /opt/meshanchor${NC}${YELLOW}                                     ║${NC}"
    echo -e "${YELLOW}║     ${NC}${GREEN}sudo bash scripts/install_noc.sh${NC}${YELLOW}                      ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}║  The second run will:                                     ║${NC}"
    echo -e "${YELLOW}║    • Detect SPI bus is active                             ║${NC}"
    echo -e "${YELLOW}║    • Present HAT selection menu                           ║${NC}"
    echo -e "${YELLOW}║    • Start meshtasticd                                    ║${NC}"
    echo -e "${YELLOW}║    • Verify everything works                              ║${NC}"
    echo -e "${YELLOW}║                                                           ║${NC}"
    echo -e "${YELLOW}╚═══════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "${CYAN}Software installed: meshtasticd, RNS, MeshAnchor${NC}"
    echo -e "${CYAN}SPI enabled in boot config - reboot activates the bus${NC}"
    echo ""
    exit 0
fi

# ─────────────────────────────────────────────────────────────────
# Post-Install Verification (CRITICAL - Issue #23)
# See: .claude/foundations/install_reliability_triage.md
# ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}╔═══════════════════════════════════════════════════════════╗${NC}"
echo -e "${CYAN}║           Verifying Installation...                       ║${NC}"
echo -e "${CYAN}╚═══════════════════════════════════════════════════════════╝${NC}"
echo ""

VERIFY_SCRIPT="$INSTALL_DIR/scripts/verify_post_install.sh"
if [[ -x "$VERIFY_SCRIPT" ]]; then
    if bash "$VERIFY_SCRIPT"; then
        echo ""
        echo -e "${GREEN}✓ Installation verified successfully${NC}"
    else
        VERIFY_EXIT=$?
        echo ""
        if [[ $VERIFY_EXIT -eq 1 ]]; then
            echo -e "${RED}╔═══════════════════════════════════════════════════════════╗${NC}"
            echo -e "${RED}║  WARNING: Installation has critical issues                ║${NC}"
            echo -e "${RED}╚═══════════════════════════════════════════════════════════╝${NC}"
            echo ""
            echo -e "${YELLOW}Review the failures above and fix before proceeding.${NC}"
            echo -e "${YELLOW}Re-run verification: sudo bash $VERIFY_SCRIPT${NC}"
        else
            echo -e "${YELLOW}⚠ Installation has warnings - review above${NC}"
        fi
    fi
else
    echo -e "${YELLOW}⚠ Verification script not found: $VERIFY_SCRIPT${NC}"
    echo -e "${YELLOW}  Skipping verification${NC}"
fi

# Enable and start MeshAnchor Map Server (NOC web UI)
echo ""
echo -e "${CYAN}Enabling MeshAnchor Map Server...${NC}"
systemctl daemon-reload
systemctl enable meshanchor-map 2>/dev/null || true
systemctl start meshanchor-map 2>/dev/null || true

# Check if map server started
sleep 2
if systemctl is-active --quiet meshanchor-map; then
    LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")
    echo -e "  ${GREEN}✓ Map Server running: http://${LOCAL_IP}:5000/${NC}"
else
    echo -e "  ${YELLOW}⚠ Map Server not running (check: journalctl -u meshanchor-map)${NC}"
fi

# Enable and start MeshAnchor Daemon (headless NOC services that feed /api/status)
echo ""
echo -e "${CYAN}Enabling MeshAnchor Daemon...${NC}"
systemctl enable meshanchor-daemon 2>/dev/null || true
systemctl start meshanchor-daemon 2>/dev/null || true

sleep 2
if systemctl is-active --quiet meshanchor-daemon; then
    echo -e "  ${GREEN}✓ MeshAnchor Daemon running (gateway bridge + node tracker active)${NC}"
else
    echo -e "  ${YELLOW}⚠ MeshAnchor Daemon not running (check: journalctl -u meshanchor-daemon)${NC}"
fi

# Offer to start services (only if services can actually run)
if [[ "$DAEMON_TYPE" != "spi-pending" && "$DAEMON_TYPE" != "placeholder" ]] && [[ -c /dev/tty ]]; then
    echo ""
    echo -e "${CYAN}Would you like to start MeshAnchor NOC now? [Y/n]${NC}"
    read -r response < /dev/tty
    if [[ ! "$response" =~ ^([nN][oO]|[nN])$ ]]; then
        echo ""
        echo -e "${GREEN}Starting MeshAnchor NOC...${NC}"
        /usr/local/bin/meshanchor-noc --start
        echo ""
        echo -e "${GREEN}NOC is running. Launch interface with: meshanchor${NC}"
    fi
fi

# Show web client URL if meshtasticd is running (the primary config interface)
if [[ "$DAEMON_TYPE" == "native" || "$DAEMON_TYPE" == "native-usb" ]]; then
    LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")
    if timeout 2 bash -c "echo >/dev/tcp/${LOCAL_IP}/9443" 2>/dev/null; then
        echo ""
        echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
        echo -e "${GREEN}║  Meshtastic Web Client Ready                              ║${NC}"
        echo -e "${GREEN}╠═══════════════════════════════════════════════════════════╣${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  ${NC}${BOLD}https://${LOCAL_IP}:9443${NC}${GREEN}                               ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  Configure your radio:                                    ║${NC}"
        echo -e "${GREEN}║    Config → LoRa     (Region, Preset, TX Power)           ║${NC}"
        echo -e "${GREEN}║    Config → Channels (PSK, channel names)                 ║${NC}"
        echo -e "${GREEN}║    Config → Device   (Node name, position)                ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}║  Also: ${NC}${BOLD}meshanchor-web${NC}${GREEN}  (shows this URL anytime)            ║${NC}"
        echo -e "${GREEN}║                                                           ║${NC}"
        echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
    fi
fi

echo ""
echo -e "${CYAN}Documentation:${NC} https://github.com/Nursedude/meshanchor"
echo -e "${CYAN}Made with aloha for the mesh community${NC}"
echo ""
