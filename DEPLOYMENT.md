# Deploying Jaapje

This runbook deploys the **current single-process voice app on a 64-bit Raspberry Pi with the ReSpeaker XVF3800**. The normal entrypoint requires that hardware: its read-only preflight and live AEC-convergence checks are mandatory, even though some older development notes describe generic laptop audio.

Testing and Production use **the same checkout, locked Python environment, credentials, hardware, model, audio settings and systemd template**. Only the instance name, private state directory and boot enablement differ. Run one instance at a time. A second checkout/venv is not a production deployment mechanism here.

These commands use the existing operator account `robert`, application checkout `/home/robert/jaapje`, and an ext4 SSD mounted at `/mnt/ssd`. If the operator or checkout differs, replace those values consistently, including in the unit below. Run shell commands as `robert`; use `sudo` only where shown. Remote administration should remain behind Tailscale; the app needs outbound NRC/Gemini access, not an exposed inbound application port.

These are interactive runbook steps, not an unattended installer. Stop at the first failed command; do not continue into release switching, backup restoration or service startup after an error.

## Common preparation

Complete these steps once before either environment. For an update to an existing deployment, use [Updates and rollback](#updates-and-rollback) instead of changing files underneath a running process.

Stop any previously installed Jaapje service or manually launched voice process before changing the checkout or using its audio hardware. The new template's lock coordinates its two instances, not older/manual launchers.

### 1. Check the machine and SSD

```bash
uname -m
mountpoint --quiet /mnt/ssd
findmnt --mountpoint /mnt/ssd --output TARGET,SOURCE,FSTYPE,OPTIONS
df -h /mnt/ssd
```

Require `aarch64`, the intended SSD mounted read/write at **exactly** `/mnt/ssd`, and enough free space for native audio, generated WAVs and backups. An ordinary directory on the SD card is not sufficient. The mount must also be configured persistently in `/etc/fstab`; the service checks the mount before starting.

**Do not run `scripts/setup-pi.sh` as a routine deployment/update step.** It can format `/dev/sda`, change mounts and flash hardware. A fresh device needs deliberate provisioning first; inspect that script and [XVF3800 hardware notes](docs/xvf3800-notes.md) before doing it. This runbook neither formats storage nor flashes firmware.

### 2. Install host dependencies and select the release

```bash
sudo apt-get update
sudo apt-get install -y git curl ca-certificates build-essential pkg-config \
  portaudio19-dev python3-dev libasound2-dev alsa-utils libusb-1.0-0 \
  ffmpeg poppler-utils util-linux
```

Install `uv` and Task only if they are absent. These are their [official uv](https://docs.astral.sh/uv/getting-started/installation/) and [Task](https://taskfile.dev/docs/installation#install-script) installers; review downloaded installer scripts before executing them.

```bash
# Skip this installer if command -v uv succeeds.
installer=$(mktemp)
curl -fsSL https://astral.sh/uv/install.sh -o "$installer"
sh "$installer"
rm "$installer"

# Skip this installer if command -v task succeeds.
installer=$(mktemp)
curl -fsSL https://taskfile.dev/install.sh -o "$installer"
sh "$installer" -d -b "$HOME/.local/bin"
rm "$installer"

export PATH="$HOME/.local/bin:$PATH"
uv --version
task --version
```

If the application checkout does not exist yet:

```bash
git clone https://github.com/rbrtrbrt/jaapje.git /home/robert/jaapje
```

Select the exact commit/tag intended for deployment—not an unreviewed moving branch. If `git status --short` shows local changes, resolve them outside this procedure; do not discard them.

```bash
cd /home/robert/jaapje
git status --short
git fetch origin --tags
read -r -p 'Commit or tag to deploy: ' RELEASE
git switch --detach "$RELEASE"
uv python install 3.14
uv sync --locked --dev
.venv/bin/python --version
```

Both environments deliberately retain the same development dependencies so the installed release can be checked on the device. Production launches `.venv/bin/python` directly: no dependency resolution, download or lock update occurs at service startup. Update `uv.lock` through normal development, not with `uv lock` during deployment.

### 3. Install/check XVF3800 control access

The speaker must use the XVF3800 playback path so its hardware AEC receives the reference signal. Use the stable device-name fragment `XVF3800`, not an ALSA/PyAudio index that can change after USB re-plugging.

```bash
getent group plugdev || sudo groupadd --system plugdev
sudo usermod -aG audio,plugdev robert
sudo install -m 0644 scripts/99-xvf3800.rules /etc/udev/rules.d/99-xvf3800.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb
```

Reconnect your login after changing groups, then verify `id` lists `audio` and `plugdev`. Do not work around permission failures by running Jaapje as root.

The vendor host utility and its adjacent libraries/configuration are not tracked in Git. If `tools/xvf3800/xvf_host` is missing, install the **revision pinned by this release**, not the vendor's latest branch:

```bash
cd /home/robert/jaapje
REVISION=$(.venv/bin/python -c 'from jaapje.xvf import PINNED_XVF_HOST_REVISION; print(PINNED_XVF_HOST_REVISION)')
vendor_dir=$(mktemp -d)
git clone https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY.git "$vendor_dir/vendor"
git -C "$vendor_dir/vendor" checkout --detach "$REVISION"
install -d tools/xvf3800
cp -a "$vendor_dir/vendor/host_control/rpi_64bit/." tools/xvf3800/
chmod u+x tools/xvf3800/xvf_host
rm -rf "$vendor_dir"
```

Check the binary and hardware without writing DSP settings:

```bash
.venv/bin/python -c 'from pathlib import Path; from jaapje.config import HardwareConfig; from jaapje.xvf import preflight_hardware; preflight_hardware(HardwareConfig(xvf_host_path=Path("tools/xvf3800/xvf_host"))); print("XVF3800 static preflight passed")'
arecord -l
aplay -l
```

Stop here if preflight fails. Follow its named remediation and the [hardware notes](docs/xvf3800-notes.md); do not weaken the pinned hash/firmware/settings checks. The configured firmware/settings must survive power cycling. Runtime convergence is checked separately once actual model audio plays.

### 4. Create private state and shared configuration

First stop any existing instances before manipulating their state. On an initial installation these units may not exist yet.

```bash
mountpoint --quiet /mnt/ssd && \
  sudo install -d -o robert -g robert -m 0700 \
    /mnt/ssd/jaapje \
    /mnt/ssd/jaapje/testing /mnt/ssd/jaapje/testing/nrc \
    /mnt/ssd/jaapje/production /mnt/ssd/jaapje/production/nrc \
    /mnt/ssd/jaapje/backups
umask 077
install -d -m 0700 /home/robert/.config/jaapje
test -e /home/robert/.config/jaapje/common.env || \
  install -m 0600 /dev/null /home/robert/.config/jaapje/common.env
nano /home/robert/.config/jaapje/common.env
chmod 0600 /home/robert/.config/jaapje/common.env
```

Put the real credentials into that file, using `KEY=value` syntax and quoting values containing spaces or special characters. Do not use shell `export`, command substitutions or inline comments. The file is consumed by systemd and by the NRC CLI's dotenv loader.

```dotenv
GEMINI_API_KEY="your-real-Gemini-key"
NRC_USERNAME="your-real-NRC-login"
NRC_PASSWORD="your-real-NRC-password"
```

If already configured in the checkout's `.env`, copy those values privately with an editor; do not print them, put them in command-line arguments, or commit this file. Existing environment values take precedence over the app's automatic checkout-root `.env` loading. Put any deliberate `JAAPJE_GATE_*` calibration settings in this shared file as well. Keep credentials and calibration identical in Testing and Production. `NRC_DATA_DIR` is supplied explicitly by the service and must not be a home-directory/SD-card fallback.

NRC state under each instance's `nrc/` includes subscriber text, session cookies, audio/PDF copies and SQLite history/bookmarks. Testing starts with independent state; promotion does **not** copy experimental history or caches into Production. Protect the SSD and backups physically; application-level encryption is not provided. NRC artifacts/history have no automatic retention policy—use the provider's scoped library/history operations and monitor free space.

### 5. Install the shared supervisor template

Create `/etc/systemd/system/jaapje@.service` with `sudoedit`:

```ini
[Unit]
Description=Jaapje voice assistant (%i)
Wants=network-online.target
After=network-online.target sound.target
RequiresMountsFor=/mnt/ssd
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
Type=simple
User=robert
Group=robert
SupplementaryGroups=audio plugdev
WorkingDirectory=/home/robert/jaapje
EnvironmentFile=/home/robert/.config/jaapje/common.env
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PERSONALITY_PATH=/home/robert/jaapje/personality.txt
UMask=0077
ExecStartPre=/usr/bin/mountpoint --quiet /mnt/ssd
ExecStartPre=/usr/bin/test -w /mnt/ssd/jaapje/%i/nrc
ExecStart=/usr/bin/flock --nonblock --no-fork /mnt/ssd/jaapje/audio.lock /usr/bin/env NRC_DATA_DIR=/mnt/ssd/jaapje/%i/nrc /home/robert/jaapje/.venv/bin/python -m jaapje --model gemini-3.8-live --input-device XVF3800 --output-device XVF3800 --xvf-host-path /home/robert/jaapje/tools/xvf3800/xvf_host --playback-prebuffer-ms 800 --no-transcripts
Restart=on-failure
RestartSec=10
TimeoutStopSec=60
NoNewPrivileges=true
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemd-analyze verify /etc/systemd/system/jaapje@.service
sudo systemctl daemon-reload
```

The mount check prevents silent writes to an unmounted `/mnt/ssd` directory. The shared `flock` prevents both instances from opening the audio device concurrently; it does not coordinate arbitrary manual programs. Stop one instance before starting the other. Do not enable `PrivateDevices=true`: the service needs ALSA and raw USB access. The 60-second supervisor timeout leaves room for the app's bounded signal/session/provider/audio cleanup before systemd resorts to killing it.

`--no-transcripts` disables JSONL transcript files, **not console text**: journald can retain ASR and assistant text. Restrict journal access and set an appropriate host journal retention policy. It may write to the system disk; the explicit SSD layout above covers NRC state. If JSONL is deliberately enabled later, change the shared template to `--transcript-dir /mnt/ssd/jaapje/%i/transcripts` instead, in both environments, and follow [runtime privacy/retention guidance](docs/issue-34-runtime-operations.md#running-and-privacy).

## Testing

### 1. Reserve the device and run release checks

Schedule a maintenance/test window with the device's user. These commands stop the assistant and the check records three seconds of microphone audio in memory and plays a tone.

```bash
sudo systemctl stop jaapje@production.service jaapje@testing.service
cd /home/robert/jaapje
export PATH="$HOME/.local/bin:$PATH"
uv sync --locked --dev
task check
```

Require lint, strict type checking, pytest and the audio harness all to pass. The harness must finish with `HAL test geslaagd!`; a test count or device list alone is insufficient.

### 2. Check NRC with the same credentials and Testing state

Keep the voice service stopped while running the standalone provider. Each CLI invocation is its own process: it is **not** a remote control/status client for a running voice service.

```bash
.venv/bin/python -m providers.nrc.module \
  --env-file /home/robert/.config/jaapje/common.env \
  --data-dir /mnt/ssd/jaapje/testing/nrc \
  call nrc_browse '{"action":"show","view":"contents","target":{"query":{"edition":{"mode":"exact","dates":["2025-09-04"]}}},"limit":20}'

.venv/bin/python -m providers.nrc.module \
  --env-file /home/robert/.config/jaapje/common.env \
  --data-dir /mnt/ssd/jaapje/testing/nrc \
  call nrc_library '{"action":"prepare","target":{"article_ids":["a4904943"]},"narration":{"source":"nrc"}}'

# Reuse the validated copy without source discovery, login or generation.
.venv/bin/python -m providers.nrc.module \
  --env-file /home/robert/.config/jaapje/common.env \
  --data-dir /mnt/ssd/jaapje/testing/nrc \
  call nrc_library '{"action":"prepare","target":{"article_ids":["a4904943"]},"narration":{"source":"nrc"},"access":"local_only"}'
```

Require the historical contents to include Cultureel Supplement and the native artifact to be complete/local. `accepted` is only a job acknowledgment; the `call` CLI waits for the final result. Failed authentication, denied entitlement or changed NRC structures are deployment blockers, not reasons to bypass checks.

### 3. Run the exact service and perform a voice trial

```bash
sudo systemctl start jaapje@testing.service
sudo systemctl status jaapje@testing.service --no-pager
sudo journalctl -u jaapje@testing.service -f
```

Speak after the rising listening cue. The app connects and listens immediately; there is currently no wake-word gate. Stop following the journal with Ctrl+C; this does not stop the service. Check:

1. Startup reports the selected model, successful XVF3800 static preflight and responsive capture. A short normal answer is audible; live AEC convergence succeeds after model playback, rather than failing/restarting.
2. Ask the time, open the latest Saturday NRC, list its sections and play one native article. The answer must refer to the resolved edition, not substitute RSS headlines.
3. Interrupt with a sustained instruction/question, then explicitly resume. Confirm no overlapping conversation/article audio, no lost place and working speed/volume controls. A brief “stop” can be too short for the existing speech gate; see the [known acoustic limitation](docs/issue-34-runtime-operations.md#issue-36-capturegate-duration-correction).
4. Inspect another article without losing the interrupted position; save a bookmark, restart the Testing service, and resume the saved local copy.
5. If Gemini narration will be used, explicitly request it and accept the possible API charge. Wait for preparation to finish, verify it is labelled generated Gemini audio, and try the same cached copy again. This is separate from the conversational Live model. See [provider capabilities and limitations](providers/nrc/README.md).
6. Review `[Health]` messages for capture, playback, AEC, cleanup and reconnect faults. An active systemd unit or a listening beep alone is not end-to-end acceptance.

Record the exact commit and result in the maintenance record. Do not save credentials or conversation contents in a public issue. Then stop Testing:

```bash
sudo systemctl stop jaapje@testing.service
sudo journalctl -u jaapje@testing.service -n 30 --no-pager
```

Require graceful cleanup; investigate timeouts/forced termination. Leave Testing disabled at boot.

## Production

### 1. Promote the tested release, not a different configuration

Use the same checkout/venv and shared unit tested above. Do not change model, prebuffer, gate, devices, hardware tool or transcript policy during promotion. Production uses `/mnt/ssd/jaapje/production/nrc`, not Testing's state.

```bash
sudo systemctl stop jaapje@testing.service
sudo systemctl disable jaapje@testing.service
mountpoint --quiet /mnt/ssd
git -C /home/robert/jaapje rev-parse HEAD > /mnt/ssd/jaapje/production/release-commit
sudo systemctl enable --now jaapje@production.service
sudo systemctl status jaapje@production.service --no-pager
sudo journalctl -u jaapje@production.service -n 50 --no-pager
```

With the user/operator present, repeat Testing's audible greeting/time, native article, interruption/resume and health checks using Production state. Production may need its first NRC login/download because its cache is separate. Confirm startup after a scheduled reboot; the SSD must mount and only Production should start. Do not reboot an in-use device without arranging it first.

### 2. Routine operation

```bash
sudo systemctl status jaapje@production.service --no-pager
sudo journalctl -u jaapje@production.service --since '1 hour ago' --no-pager
df -h /mnt/ssd

# Planned maintenance/shutdown:
sudo systemctl stop jaapje@production.service
# Restart after the cause has been corrected:
sudo systemctl reset-failed jaapje@production.service
sudo systemctl start jaapje@production.service
```

A repeated startup failure eventually hits the restart limit. Inspect the log: missing SSD, credentials, network/quota, USB permissions, firmware/hash/settings or capture/convergence failure require their actual remedy. Do not endlessly restart or disable safety checks. NRC/Gemini errors should be reported honestly; unavailable native alignment or an unconfigured fidelity checker is not a deployment failure.

## Updates and rollback

The shared checkout/venv must only be changed while **both instances are stopped**. Never run `git pull`, `uv sync` or edit code beneath a live process. Disable Production during the update so an accidental reboot cannot start unaccepted code; promotion re-enables it.

1. Arrange downtime, stop both instances, record the old revision and back up stopped Production state:

   ```bash
   sudo systemctl disable --now jaapje@production.service
   sudo systemctl stop jaapje@testing.service
   cd /home/robert/jaapje
   umask 077
   git rev-parse HEAD > /home/robert/.config/jaapje/previous-release
   mountpoint --quiet /mnt/ssd && \
     tar -C /mnt/ssd/jaapje -cpf "/mnt/ssd/jaapje/backups/production-$(date -u +%Y%m%dT%H%M%SZ).tar" production
   ```

   Backups contain subscriber content, cookies and personal history. Protect them like live state. Take them only after the app has stopped so the SQLite database and any WAL files form a consistent snapshot. Back up `common.env` separately through a private credential-backup process, not in Git.

2. Check for local changes, fetch/select the intended revision and sync exactly its lock:

   ```bash
   git status --short
   git fetch origin --tags
   read -r -p 'Commit or tag to deploy: ' RELEASE
   git switch --detach "$RELEASE"
   uv sync --locked --dev
   ```

3. Repeat **Testing**, then **Production**. Reinstall/reload the shared unit only if its documented content changed. Production state remains in place; never replace it with Testing state.

4. If the release fails acceptance, keep both instances stopped and restore the previous code/environment:

   ```bash
   cd /home/robert/jaapje
   git switch --detach "$(cat /home/robert/.config/jaapje/previous-release)"
   uv sync --locked --dev
   ```

   Check that release's state-format compatibility before starting it. If state must also be restored, first preserve the failed-release directory, then restore the corresponding backup—do not merge SQLite files or overwrite it in place:

   ```bash
   read -r -p 'Absolute path of matching Production backup .tar: ' BACKUP
   mountpoint --quiet /mnt/ssd && \
     mv /mnt/ssd/jaapje/production "/mnt/ssd/jaapje/production.failed-$(date -u +%Y%m%dT%H%M%SZ)" && \
     tar -C /mnt/ssd/jaapje -xpf "$BACKUP"
   ```

   Restore the matching supervisor/configuration too if those changed, run the acceptance checks, then repeat the Production promotion, including `enable --now`. Keep the failed state private for diagnosis; remove old backups only under an explicit retention decision.
