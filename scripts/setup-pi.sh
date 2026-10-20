#!/bin/bash
# ---------------------------------------------------------------------------
# setup-pi.sh — Idempotent setup script for Jaapje on Raspberry Pi
# ---------------------------------------------------------------------------
# Does the following (each step skips if already done):
#   1.  Format and mount the 128GB SSD (/dev/sda → ext4 → /mnt/ssd)
#   2.  Flash XVF3800 firmware if mic capture is broken, then set and persist
#       its ALSA PCM volumes (speaker amp output)
#   2b. Install the XVF3800 control plane (udev rule + xvf_host) and apply the
#       AEC configuration — must follow 2, since a re-flash resets it
#   3.  Install system packages (portaudio19-dev, python3-dev, libasound2-dev, dfu-util)
#   4.  Install uv (Python package manager)
#   5.  Create .env from .env.example (prompts for GEMINI_API_KEY if missing)
#   6.  Install Python dependencies via uv sync
#   7.  Test audio devices (Respeaker mic array + speaker)
# ---------------------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
SSD_DEV="/dev/sda"
SSD_MOUNT="/mnt/ssd"
TIMESTAMP="[setup-pi] $(date '+%H:%M:%S')"

log()  { echo -e "\033[1;36m${TIMESTAMP}\033[0m $*"; }
ok()   { echo -e "\033[1;32m${TIMESTAMP}\033[0m ✓ $*"; }
warn() { echo -e "\033[1;33m${TIMESTAMP}\033[0m ⚠ $*"; }
die()  { echo -e "\033[1;31m${TIMESTAMP}\033[0m ✗ $*"; exit 1; }

# The ALSA card index is not stable across a USB re-plug (observed moving
# 2 -> 1 on this board), so every step below resolves it by name instead of
# hardcoding a number. Echoes empty if the device isn't currently enumerated.
find_xvf3800_card() {
    arecord -l 2>/dev/null | sed -n 's/^card \([0-9]*\): .*XVF3800.*/\1/p' | head -1
}

# True (and sets XVF3800_CARD) only if the XVF3800 is currently enumerated.
# Re-resolves on every call rather than caching, since the index isn't
# stable across a re-plug or a DFU re-flash.
xvf3800_enumerated() {
    XVF3800_CARD="$(find_xvf3800_card)"
    [ -n "${XVF3800_CARD}" ]
}

# ---------------------------------------------------------------------------
# Check that we can sudo
# ---------------------------------------------------------------------------
sudo -v || die "Need sudo privileges. Run with a user that has sudo access."

# ---------------------------------------------------------------------------
# 1. Format and mount the SSD
# ---------------------------------------------------------------------------
log "=== Step 1: SSD setup ==="

if lsblk -no FSTYPE "${SSD_DEV}" 2>/dev/null | grep -q .; then
    ok "SSD already has filesystem: $(lsblk -no FSTYPE "${SSD_DEV}")"
else
    log "No filesystem on ${SSD_DEV} — formatting as ext4"
    sudo mkfs.ext4 -F "${SSD_DEV}" || die "Failed to format ${SSD_DEV}"
    ok "SSD formatted as ext4"
fi

# Create mount point
if [ ! -d "${SSD_MOUNT}" ]; then
    sudo mkdir -p "${SSD_MOUNT}"
    ok "Created mount point ${SSD_MOUNT}"
else
    ok "Mount point ${SSD_MOUNT} already exists"
fi

# Add to fstab if not already there
FSTAB_ENTRY="${SSD_DEV} ${SSD_MOUNT} ext4 defaults,noatime 0 2"
if grep -qF "${SSD_DEV}" /etc/fstab 2>/dev/null; then
    ok "SSD already in /etc/fstab"
else
    echo "${FSTAB_ENTRY}" | sudo tee -a /etc/fstab > /dev/null
    ok "Added SSD to /etc/fstab"
fi

# Mount if not already mounted
if mountpoint -q "${SSD_MOUNT}" 2>/dev/null; then
    ok "SSD already mounted at ${SSD_MOUNT}"
else
    sudo mount "${SSD_MOUNT}" || die "Failed to mount SSD"
    ok "SSD mounted at ${SSD_MOUNT}"
fi

# Fix ownership to current user
sudo chown -R "$(whoami):$(whoami)" "${SSD_MOUNT}" 2>/dev/null || true

# Create Jaapje data directories
mkdir -p "${SSD_MOUNT}/memory"

ok "=== SSD setup complete ==="

# ---------------------------------------------------------------------------
# 2. Flash XVF3800 firmware (Respeaker 4-Mic Array)
# ---------------------------------------------------------------------------
log "=== Step 2: XVF3800 firmware ==="

XVF3800_FW_URL="https://raw.githubusercontent.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/master/xmos_firmwares/usb/respeaker_xvf3800_usb_dfu_firmware_v2.0.9.bin"
XVF3800_FW_FILE="/tmp/xvf3800_firmware.bin"
XVF3800_VIDPID="2886:001a"

# Check if firmware already flashed (mic captures audio)
if xvf3800_enumerated && arecord -D "hw:${XVF3800_CARD},0" -f S16_LE -r 16000 -c 2 -d 1 /tmp/_mic_test.wav 2>/dev/null; then
    ok "Respeaker mic already captures audio — firmware OK"
else
    log "Respeaker mic not capturing — checking DFU device..."
    if ! dpkg -s dfu-util >/dev/null 2>&1; then
        log "Installing dfu-util..."
        sudo apt-get install -y dfu-util || die "Failed to install dfu-util"
    fi

    if sudo dfu-util -l 2>/dev/null | grep -q "${XVF3800_VIDPID}"; then
        log "XVF3800 detected in DFU mode"

        if [ ! -f "${XVF3800_FW_FILE}" ]; then
            log "Downloading firmware v2.0.9..."
            curl -L -o "${XVF3800_FW_FILE}" "${XVF3800_FW_URL}" || die "Firmware download failed"
        fi

        log "Flashing firmware..."
        sudo dfu-util -R -e -a 1 -D "${XVF3800_FW_FILE}" || die "Firmware flash failed"
        ok "Firmware flashed — waiting for device to restart..."
        sleep 3

        # Verify capture works after flash. Re-resolve the card number — a
        # fresh enumeration after DFU may not land on the same index.
        if xvf3800_enumerated \
                && arecord -D "hw:${XVF3800_CARD},0" -f S16_LE -r 16000 -c 2 -d 2 /tmp/_mic_test.wav 2>/dev/null; then
            ok "Respeaker mic now captures audio"
        else
            warn "Mic still not capturing after flash — may need power cycle or different firmware"
        fi
    else
        warn "XVF3800 not found in DFU mode (${XVF3800_VIDPID})"
        warn "Ensure USB cable is connected to the XMOS USB-C port (next to 3.5mm jack)"
        warn "Skipping firmware flash — mic may not work"
    fi
fi

# Seeed documents low Linux speaker output as an ALSA mixer issue.
# PCM,1 is the mono speaker output; PCM,0 is stereo/headphone. Max both.
if xvf3800_enumerated \
        && amixer -c "${XVF3800_CARD}" sset PCM,0 60,60 >/dev/null 2>&1 \
        && amixer -c "${XVF3800_CARD}" sset PCM,1 60 >/dev/null 2>&1; then
    ok "Respeaker PCM playback volumes set to 100%"
    sudo alsactl store >/dev/null 2>&1 || warn "Could not persist ALSA mixer levels"
else
    warn "Could not set Respeaker PCM volumes — check card number with aplay -l"
fi

rm -f /tmp/_mic_test.wav

ok "=== XVF3800 firmware complete ==="

# ---------------------------------------------------------------------------
# 2b. XVF3800 DSP control plane + AEC configuration
# ---------------------------------------------------------------------------
log "=== Step 2b: XVF3800 AEC configuration ==="

XVF3800_TOOLS="${REPO_DIR}/tools/xvf3800"
XVF3800_REPO="https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY.git"
XVF3800_AEC_CONFIG="${REPO_DIR}/configs/xvf3800-aec.txt"

# Unprivileged access to the USB control interface. Without this the node is
# root-only, so neither this script's config step nor any apply-on-boot unit
# can reach the DSP. The user must be in 'plugdev'.
if [ ! -f /etc/udev/rules.d/99-xvf3800.rules ]; then
    log "Installing udev rule for XVF3800 control access..."
    sudo cp "${REPO_DIR}/scripts/99-xvf3800.rules" /etc/udev/rules.d/ \
        && sudo udevadm control --reload-rules \
        && sudo udevadm trigger \
        && ok "udev rule installed" \
        || warn "Could not install udev rule — xvf_host will need sudo"
fi

# xvf_host is a vendor binary; fetched rather than committed.
if [ ! -x "${XVF3800_TOOLS}/xvf_host" ]; then
    log "Fetching xvf_host control utility..."
    _xvf_tmp="$(mktemp -d)"
    if git clone --depth 1 "${XVF3800_REPO}" "${_xvf_tmp}/repo" >/dev/null 2>&1; then
        mkdir -p "${XVF3800_TOOLS}"
        cp "${_xvf_tmp}"/repo/host_control/rpi_64bit/* "${XVF3800_TOOLS}/"
        chmod +x "${XVF3800_TOOLS}/xvf_host"
        ok "xvf_host installed to tools/xvf3800/"
    else
        warn "Could not fetch xvf_host — skipping AEC configuration"
    fi
    rm -rf "${_xvf_tmp}"
fi

# Apply the tuned AEC configuration and save it to the chip's flash.
#
# The saved config survives reboots and USB re-plugs, so this is a
# reproducibility measure rather than a correctness one — EXCEPT after a
# firmware re-flash, which resets it. Since step 2 above may have just
# re-flashed, always re-apply here.
#
# I2S_DAC_DSP_ENABLE=0 is the critical line: at 1 the DSP takes its echo
# reference from I2S, which nothing drives on this board, and the AEC
# cancels against silence. See docs/xvf3800-notes.md.
if [ -x "${XVF3800_TOOLS}/xvf_host" ]; then
    if LD_LIBRARY_PATH="${XVF3800_TOOLS}" "${XVF3800_TOOLS}/xvf_host" VERSION >/dev/null 2>&1; then
        # Applied one command at a time rather than via --execute-command-list.
        # That batch mode overruns the device's control queue part-way through
        # a list this long (SERVICER_QUEUE_FULL, reproducible at ~12 writes) and
        # aborts, which would leave the DSP half-configured and unsaved.
        # Pacing the writes also lets us name the command that failed, and lets
        # the config file carry comments.
        _aec_failed=0
        while IFS= read -r _cmd || [ -n "${_cmd}" ]; do
            case "${_cmd}" in ''|\#*) continue ;; esac
            # shellcheck disable=SC2086 -- each line is a command plus its args
            if ! LD_LIBRARY_PATH="${XVF3800_TOOLS}" "${XVF3800_TOOLS}/xvf_host" \
                    ${_cmd} >/dev/null 2>&1; then
                warn "AEC config command failed: ${_cmd}"
                _aec_failed=1
            fi
            sleep 0.15
        done < "${XVF3800_AEC_CONFIG}"

        if [ "${_aec_failed}" -eq 0 ]; then
            LD_LIBRARY_PATH="${XVF3800_TOOLS}" "${XVF3800_TOOLS}/xvf_host" \
                SAVE_CONFIGURATION 1 >/dev/null 2>&1 \
                && ok "AEC configuration applied and saved to flash" \
                || warn "AEC configuration applied but could not be saved to flash"
        else
            warn "AEC configuration incomplete — NOT saving to flash"
            warn "Echo cancellation may not work; see docs/xvf3800-notes.md"
        fi

        # The one parameter the whole spike turns on: at 1 the DSP takes its
        # echo reference from I2S, which nothing drives here, and cancels
        # against silence.
        _i2s="$(LD_LIBRARY_PATH="${XVF3800_TOOLS}" "${XVF3800_TOOLS}/xvf_host" \
                 I2S_DAC_DSP_ENABLE 2>/dev/null \
                 | awk '/^I2S_DAC_DSP_ENABLE/ {print $NF}')"
        if [ "${_i2s}" = "0" ]; then
            ok "Verified I2S_DAC_DSP_ENABLE=0 (AEC reference path is live)"
        else
            warn "I2S_DAC_DSP_ENABLE is not 0 — hardware AEC will NOT work"
        fi
    else
        warn "xvf_host cannot reach the device — check the udev rule, then re-run"
    fi
fi

ok "=== XVF3800 AEC configuration complete ==="

# ---------------------------------------------------------------------------
# 3. Install system packages
# ---------------------------------------------------------------------------
log "=== Step 3: System packages ==="

SYSTEM_PACKAGES=(
    portaudio19-dev
    python3-dev
    libasound2-dev
    dfu-util
    ffmpeg
    poppler-utils
)

PACKAGES_TO_INSTALL=()
for pkg in "${SYSTEM_PACKAGES[@]}"; do
    if dpkg -s "${pkg}" >/dev/null 2>&1; then
        ok "Already installed: ${pkg}"
    else
        PACKAGES_TO_INSTALL+=("${pkg}")
    fi
done

if [ ${#PACKAGES_TO_INSTALL[@]} -gt 0 ]; then
    log "Installing: ${PACKAGES_TO_INSTALL[*]}"
    sudo apt-get update -qq
    sudo apt-get install -y "${PACKAGES_TO_INSTALL[@]}" || die "apt-get install failed"
    ok "Installed: ${PACKAGES_TO_INSTALL[*]}"
else
    ok "All system packages already installed"
fi

ok "=== System packages complete ==="

# ---------------------------------------------------------------------------
# 4. Install uv
# ---------------------------------------------------------------------------
log "=== Step 4: uv (Python package manager) ==="

if command -v uv &>/dev/null; then
    ok "uv already installed: $(uv --version)"
else
    log "Installing uv…"
    curl -LsSf https://astral.sh/uv/install.sh | sh || die "uv install failed"
    # Ensure uv is on PATH for this session
    export PATH="${HOME}/.local/bin:${PATH}"
    ok "uv installed: $(uv --version)"
fi

ok "=== uv complete ==="

# ---------------------------------------------------------------------------
# 5. Create .env file
# ---------------------------------------------------------------------------
log "=== Step 5: Environment file ==="
cd "${REPO_DIR}"

if [ -f ".env" ] && grep -q '^GEMINI_API_KEY=[A-Za-z0-9]' .env 2>/dev/null; then
    ok ".env already exists with API key"
else
    if [ -f ".env.example" ]; then
        cp .env.example .env
        ok "Created .env from .env.example"
        warn "EDIT .env and add your GEMINI_API_KEY before running the agent:"
        warn "  nano ${REPO_DIR}/.env"
    else
        warn ".env.example not found — creating empty .env"
        echo "GEMINI_API_KEY=" > .env
        warn "EDIT .env and add your GEMINI_API_KEY before running."
    fi
fi

ok "=== .env setup complete ==="

# ---------------------------------------------------------------------------
# 6. Install Python dependencies
# ---------------------------------------------------------------------------
log "=== Step 6: Python dependencies ==="
cd "${REPO_DIR}"

if uv sync --dev 2>&1; then
    ok "Python dependencies installed (uv sync --dev)"
else
    die "uv sync failed"
fi

ok "=== Python dependencies complete ==="

# ---------------------------------------------------------------------------
# 7. Test audio devices
# ---------------------------------------------------------------------------
log "=== Step 7: Audio device test ==="
cd "${REPO_DIR}"

log "Running audio HAL smoke test…"
echo "----------------------------------------"
if uv run python -m jaapje.test_audio 2>&1; then
    ok "Audio test passed"
else
    warn "Audio test had issues — check device connections"
fi
echo "----------------------------------------"

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
log ""
log "==========================================="
log "  Jaapje Pi setup complete!"
log "==========================================="
log ""

log "Audio devices:"
log "  Capture (mic):     $(arecord -l 2>/dev/null | grep 'card [0-9]' | head -1 || echo 'check arecord -l')"
log "  Playback (speaker): $(aplay -l 2>/dev/null | grep 'XVF3800' | head -1 || echo 'check aplay -l')"
log ""

log "To list all audio devices and their indices:"
log "  uv run python -m jaapje.test_audio"
log ""

log "To start the agent (Respeaker mic + speaker):"
log "  cd ${REPO_DIR}"
log "  uv run python -m jaapje --input-device XVF3800 --output-device XVF3800"
log "  (selects by name — the ALSA card index moves across a USB re-plug)"
log ""

if [ -f ".env" ] && ! grep -q '^GEMINI_API_KEY=[A-Za-z0-9]' .env 2>/dev/null; then
    warn "Remember to add your GEMINI_API_KEY to .env before running!"
fi
