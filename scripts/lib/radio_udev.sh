# shellcheck shell=bash
# Radio udev rules: GROUP-scoped 0660, never world-open (SEC-3/A twin of
# MeshForge 414fd292, 2026-12-04). Sourced by install_noc.sh; tests run the
# real function with the privileged commands stubbed on PATH
# (tests/test_radio_udev_mode.py).
#
#   ma_install_radio_udev <rules-file> <operator>
#
# 0660 is only safe if every opener keeps access, so the groups the rules name
# are settled FIRST: group spi EXISTS (udev drops an unknown GROUP and an SPI
# HAT goes root-only for the non-root meshtasticd user) and the operator is IN
# dialout (an operator-run rnsd on an RNode, a MeshCore radio, a non-sudo TUI
# probe — all previously masked by 0666). Then the rules are written ONLY when
# the file is absent: an existing one may be operator-edited and is never
# rewritten — but never silently kept either.

ma_radio_udev_rules() {
    cat << 'UDEV_RULES'
# Meshtastic USB devices
# T-Beam, Heltec, RAK, etc.
# MODE 0660 + GROUP, never world-open (SEC-3/A): only root, the meshtasticd user
# (dialout+spi) and the operator (dialout) may open a radio.

# Silicon Labs CP210x
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", MODE="0660", GROUP="dialout"

# CH340/CH341 (USB serial AND USB-to-SPI for Meshtoad)
SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="7523", MODE="0660", GROUP="dialout"
SUBSYSTEM=="usb", ATTRS{idVendor}=="1a86", ATTRS{idProduct}=="5512", MODE="0660", GROUP="dialout"

# FTDI
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", MODE="0660", GROUP="dialout"

# ESP32 native USB
SUBSYSTEM=="tty", ATTRS{idVendor}=="303a", ATTRS{idProduct}=="1001", MODE="0660", GROUP="dialout"

# SPI device permissions (for native meshtasticd)
SUBSYSTEM=="spidev", MODE="0660", GROUP="spi"
UDEV_RULES
}

ma_install_radio_udev() {
    local rules_file="$1" operator="$2"
    local Y="${YELLOW:-}" N="${NC:-}"
    if [[ -z "$rules_file" || -z "$operator" || "$operator" == "root" ]]; then
        echo "radio_udev: refusing — no operator resolved ('$operator'); set MESHANCHOR_OPERATOR=<user>" >&2
        return 1
    fi
    groupadd -f -r spi 2>/dev/null \
        || echo -e "  ${Y}⚠ could not create group spi — SPI radios fall back to root-only${N}"
    local was_in=false
    id -nG "$operator" 2>/dev/null | tr ' ' '\n' | grep -qx dialout && was_in=true
    if usermod -aG dialout "$operator" 2>/dev/null; then
        $was_in || echo -e "  ${Y}⚠ $operator joins dialout now — log out and back in (reboot for user-scope services) before using a USB radio as $operator${N}"
    else
        echo -e "  ${Y}⚠ could not add $operator to dialout — USB radios need it${N}"
    fi

    if [[ ! -f "$rules_file" ]]; then
        echo "  Creating udev rules for radio devices..."
        ma_radio_udev_rules > "$rules_file"
        udevadm control --reload-rules 2>/dev/null \
            || echo -e "  ${Y}⚠ udevadm reload failed — rules apply after reboot/replug${N}"
        udevadm trigger 2>/dev/null || true
    else
        echo "  Keeping existing $rules_file (not rewritten)"
        if grep -q '0666' "$rules_file" 2>/dev/null; then
            echo -e "  ${Y}⚠ it opens radios to every local user (mode 0666) — SECURITY.md \"Known gaps\" has the one-line fix${N}"
        fi
    fi
}
