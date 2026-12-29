# Deploying Jaapje

This runbook targets the **R1 single-process application on a 64-bit Raspberry Pi 4 with the ReSpeaker XVF3800, PCM2704 hi-fi output and SSD**. Read-only hardware preflight and actual-model-emission AEC convergence remain mandatory. An installed service, passing unit tests or historical acoustic evidence does not establish final R1 qualification; use the dated [release ledger](docs/memory-release-acceptance.md).

Before the first user handover, follow the ordered [R1 first-release acceptance plan](docs/r1-first-release-plan.md), including source acquisition, physical audio/wake, real-user learning, tailnet/resource, recovery and cost gates. Installation alone is not release approval.

Testing and Production use **the same checkout, locked Python environment, credentials, hardware, model, audio settings and systemd template**. Only the instance name, private state directory and boot enablement differ. Run one instance at a time. A second checkout/venv is not a production deployment mechanism here.

These commands use operator `robert`, checkout `/home/robert/jaapje` and an ext4 SSD mounted at `/mnt/ssd`. Adapt all three consistently, including the tracked service template, on another installation. SSH and the passwordless admin panel use Tailscale only; do not expose the panel through public Funnel, port forwarding or a web terminal.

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
  ffmpeg poppler-utils util-linux chromium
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

The vendor host utility and its adjacent libraries/configuration are not tracked in Git. If `tools/xvf3800/xvf_host` is missing, preflight reports a hash mismatch, or the recovery firmware file is absent, install the **revision pinned by this release**, not the vendor's latest branch. `scripts/setup-pi.sh` fetches the vendor's current branch, so an existing executable from provisioning may still need replacement. The following also installs the exact firmware file named by preflight's recovery command; copying it does not flash the device:

```bash
cd /home/robert/jaapje
REVISION=$(.venv/bin/python -c 'from jaapje.xvf import PINNED_XVF_HOST_REVISION; print(PINNED_XVF_HOST_REVISION)')
vendor_dir=$(mktemp -d)
git clone https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY.git "$vendor_dir/vendor"
git -C "$vendor_dir/vendor" checkout --detach "$REVISION"
install -d tools/xvf3800
cp -a "$vendor_dir/vendor/host_control/rpi_64bit/." tools/xvf3800/
chmod u+x tools/xvf3800/xvf_host
install -d tools/xvf3800/xmos_firmwares/usb
install -m 0644 \
  "$vendor_dir/vendor/xmos_firmwares/usb/respeaker_xvf3800_usb_dfu_firmware_v2.0.9.bin" \
  tools/xvf3800/xmos_firmwares/usb/
rm -rf "$vendor_dir"
```

Check the binary and hardware without writing DSP settings:

```bash
.venv/bin/python -c 'from pathlib import Path; from jaapje.config import HardwareConfig; from jaapje.xvf import preflight_hardware; preflight_hardware(HardwareConfig(xvf_host_path=Path("tools/xvf3800/xvf_host"))); print("XVF3800 static preflight passed")'
arecord -l
aplay -l
```

Stop here if preflight fails. Follow its named remediation and the [hardware notes](docs/xvf3800-notes.md); do not weaken the pinned hash/firmware/settings checks. The configured firmware/settings must survive power cycling. Runtime convergence is checked separately once actual model audio plays.

Firmware recovery requires `dfu-util` (`sudo apt-get install -y dfu-util`) and a deliberate maintenance window with all audio owners stopped. Flashing resets saved DSP configuration: reapply the required settings from the hardware notes, then rerun static preflight. Do not substitute another firmware variant or version.

Runtime startup also checks actual capture with a bounded independent `arecord`
probe. It holds the XVF3800 playback endpoint open with silent stereo samples,
because capture-only operation can report an I/O error on otherwise healthy
hardware. This runtime preflight changes no DSP settings and never resets USB
automatically; it remains mandatory even after the separate boot readiness gate.

The boot-enabled `xvf3800-startup.service` waits up to ten seconds for ALSA device
discovery, checks the pinned host binary hash/revision, firmware and required
static controls, then runs an **eight-second clocked capture probe**. A healthy device is left untouched: no reset or tuning
write. Only capture failure permits recovery: snapshot the live values of every
canonical command in `configs/xvf3800-aec.txt` plus the required preflight controls,
issue **one DSP `REBOOT`**, wait about eight seconds for rediscovery, restore the
snapshot with paced writes, verify readbacks/static preflight, then repeat the
clocked capture probe. The tuning file identifies controls; recovery restores
their captured live values, not file defaults. A snapshot, restore, verification
or final capture failure fails the gate. There is no `SAVE_CONFIGURATION`, flash
write, root access, sysfs USB reset, automatic fallback or endless retry. The service has a
90-second startup limit and never starts a cloud voice process.

The XVF3800 is on a powered hub: a Pi reboot or USB authorization toggle does
not necessarily remove device power. A real device power cycle restored capture
when a USB reset did not. If bounded DSP recovery fails, stop all audio owners and
physically remove/reapply the microphone's power (including any alternate power
feed), then retry readiness. This is a recovery mechanism, **not proven prevention
of the boot failure**; actual reboot acceptance remains outstanding until an
arranged Pi reboot with the powered hub left on records success.

The standalone `scripts/xvf3800_watchdog.py` uses the same clocked probe but is a
separate diagnostic tool, not this startup service. Stop all voice/audio owners
before running it, and never schedule it (including `--prudent`) alongside voice.
Its optional sysfs authorization reset re-enumerates USB, not physical power.

### 4. Create private state and shared configuration

Stop both instances before changing state. Verify the real SSD mount before creating directories; otherwise an ordinary `/mnt/ssd` directory could silently put private content on the SD card.

```bash
mountpoint --quiet /mnt/ssd
sudo install -d -o robert -g robert -m 0700 \
  /mnt/ssd/jaapje /mnt/ssd/jaapje/backups /mnt/ssd/music
for instance in testing production; do
  sudo install -d -o robert -g robert -m 0700 \
    "/mnt/ssd/jaapje/$instance" \
    "/mnt/ssd/jaapje/$instance/memory" \
    "/mnt/ssd/jaapje/$instance/state" \
    "/mnt/ssd/jaapje/$instance/passend-lezen" \
    "/mnt/ssd/jaapje/$instance/music" \
    "/mnt/ssd/jaapje/$instance/diagnostics" \
    "/mnt/ssd/jaapje/$instance/recordings" \
    "/mnt/ssd/jaapje/$instance/tmp" \
    "/mnt/ssd/jaapje/$instance/cache"
done
umask 077
test -e /mnt/ssd/jaapje/audio.lock || touch /mnt/ssd/jaapje/audio.lock
chmod 0600 /mnt/ssd/jaapje/audio.lock
install -d -m 0700 /home/robert/.config/jaapje /home/robert/.config/jaapje/mission
test -e /home/robert/.config/jaapje/common.env || \
  install -m 0600 /dev/null /home/robert/.config/jaapje/common.env
test -e /home/robert/.config/jaapje/mission/habit-mission.txt || \
  install -m 0600 habit-mission.txt /home/robert/.config/jaapje/mission/habit-mission.txt
nano /home/robert/.config/jaapje/common.env
chmod 0600 /home/robert/.config/jaapje/common.env
```

The shared file uses systemd-compatible `KEY=value` syntax: no shell `export`, substitutions or inline comments. Transfer existing `.env` credentials privately with an editor, never through printed command lines or Git.

```dotenv
GEMINI_API_KEY="your-Gemini-key"
PASSEND_LEZEN_EMAIL="your-Passend-Lezen-login"
PASSEND_LEZEN_PASSWORD="your-Passend-Lezen-password"
JAAPJE_GEMINI_MODEL="gemini-4-live"
JAAPJE_ADMIN_INTERFACE="tailscale0"
JAAPJE_PL_DOWNLOAD_CONDITIONS_ACCEPTED=true
JAAPJE_PL_OFFLINE_AUTHORIZED=true
JAAPJE_TTS_AUTHORIZED=true
```

The three enabled policy lines above reflect this operator's explicit confirmation
of download terms, continuing offline rights, subscriber-text Gemini processing and
spending permission. They are not permissions for another account or deployment:
the code and `.env.example` default false. Current approved values are in
`/home/robert/jaapje/.env`; service deployment requires privately transferring them
to `/home/robert/.config/jaapje/common.env`.

CLI arguments override environment settings; environment settings override shipped defaults. The checkout-root `.env` does not overwrite an already supplied environment value. Keep credentials, calibration and explicit model selection identical between Testing and Production. Invalid models fail visibly; there is no automatic substitute. Standalone NRC credentials remain separate and are not a daily-paper fallback for R1.

For local **“Jo Jaapje”** detection, use the bundled `wakeword-training/jo_jaapje.onnx`
and threshold `0.80`. Check `common.env` and `.env` for stale `JAAPJE_WAKE_MODEL`
or `JAAPJE_WAKE_THRESHOLD` overrides (`--wake-model` and `--wake-threshold` take
precedence). A missing wake model stops startup. Deploy and roll back the detector,
model and locked environment together with both instances stopped: the streaming
LiveKit WakeWord 2 model is incompatible with the earlier runtime and vice versa.

Live uses automatic speech detection with `--vad-start-sensitivity high`
and `--vad-prefix-padding-ms 120` after local gating. The earlier server settings
were `low` and `400`. Check short Dutch questions, isolated “Stop”, longer
interruptions **and** uninterrupted speech on Testing before promotion. The local
`Lokale onderbreking` and Gemini `Onderbroken` log entries are distinct; neither
proves an answer reached the speaker. Do not lower the sustained gate threshold
to accommodate quiet wake commands.

An existing `common.env` model pin overrides the new `gemini-4-live` default. For
Testing-only qualification while Production is still pinned, a `jaapje@testing.service.d/`
drop-in named `live-model-trial.conf` with `[Service]` and `UnsetEnvironment=JAAPJE_GEMINI_MODEL`
lets Testing use the checkout default (ensure `.env` has no model pin either).
Confirm the selected model in the startup log. Before promotion, set the shared pin
to the qualified model, remove only that trial drop-in from `/etc/systemd/system/jaapje@testing.service.d/`,
run `sudo systemctl daemon-reload` and repeat Testing with the shared settings.
Remove the trial drop-in and reload on rollback too. Roll back the release and model
pin together: Gemini 3.8 Live lacks the extended voice library required by Tova.

Content tools are installed only when `--data-dir`/`JAAPJE_DATA_DIR` is supplied. The unit supplies the instance root; leaving it unset is the supported wake/time/memory-only development mode. Missing Passend Lezen credentials remain an explicit source-local authentication failure, not anonymous login or a shutdown of music/voice/admin.

| Setting | Environment | Default / constraint |
| --- | --- | --- |
| `--data-dir` | `JAAPJE_DATA_DIR` | Unset; explicit absolute private instance root required for content |
| `--storage-mount` | `JAAPJE_STORAGE_MOUNT` | `/mnt/ssd`; must be an actual mounted filesystem before content directories are created |
| `--pl-data-dir` | `JAAPJE_PL_DATA_DIR` | `<data-dir>/passend-lezen`, within the instance/SSD |
| `--music-state-dir` | `JAAPJE_MUSIC_STATE_DIR` | `<data-dir>/music`, within the instance/SSD |
| `--music-root` | `JAAPJE_MUSIC_ROOT` | `/mnt/ssd/music`; administrator library, separate from writable instance state |
| `--music-device` | `JAAPJE_MUSIC_DEVICE` | `USB Composite Device`; verify the actual PCM2704 route, never assume it from this fragment |
| `--cache-cap-percent` | `JAAPJE_CACHE_CAP_PERCENT` | `80`, filesystem cap; protected artifacts are not eviction candidates |
| `--tts-authorized` | `JAAPJE_TTS_AUTHORIZED` | `false`; CLI accepts `true` or `false` |
| Download terms | `JAAPJE_PL_DOWNLOAD_CONDITIONS_ACCEPTED` | `false`; set true only after the actual account terms are accepted |
| Offline source rights | `JAAPJE_PL_OFFLINE_AUTHORIZED` | `false`; possession of cached bytes does not establish continuing rights |

External narration stays disabled until source rights, Gemini text processing and spending are explicitly authorized. Narration uses only `gemini-3.8-flash-tts`, never a substitute. Download/offline policy values accept explicit `true/false` or `1/0`; invalid policy configuration fails visibly. These gates are not inferred from supplied credentials.

Jaapje conversations and bundled announcements use female **Tova** (`en-us-tova`).
Live requests Dutch (`nl-NL`); check pronunciation on the deployed route. Trouw uses
female **Kore**; NRC uses female **Sulafat**. Canonical publication identity selects
the fixed newspaper voice; conflicting tool requests and stale cached/restored
renditions refuse playback rather than silently changing voices. Recorded audiobooks
keep their source narrator. The fixed IDs live in `config.py`; there is no silent
voice/model fallback. Regenerate bundled WAVs with `scripts/generate_announcements.py`
when deliberately changing the assistant voice, then repeat acoustic qualification.
Deploy the complete announcements directory, including `offer_book.wav`,
`offer_newspaper.wav`, `offer_music.wav`, `choose_source.wav` and
`playback_failed.wav`. Missing or invalid host speech prevents startup.

| Data | Deployment location | Ownership |
| --- | --- | --- |
| Human-editable Markdown | `/mnt/ssd/jaapje/<instance>/memory` | Memory worker; pinning is visibility, not authority |
| Allocation, rename, habit, analysis and projection-order state | `.../state/memory` plus hidden initialization/high-water markers under the memory root | Operational state, excluded from discovery; loss is not a reset |
| Authorized artifacts and canonical reading history | `.../passend-lezen` | Provider; evictable artifacts never own progress |
| Exact music plan, recency and level | `.../music` | Music player; restart restores paused |
| Administrator-supplied music | `/mnt/ssd/music` | Administrator; service sandbox is read-only here |
| Rich diagnostic learning ledger | `.../diagnostics` | Existing transcript writer; separate 12-month/5-GB budget |
| Optional conversation audio | `.../recordings` | Persistent admin opt-in, initially off; 14 days/20 GiB, separate from text |
| Browser scratch/cache | `.../tmp`, `.../cache` | Private scratch, not durable history; no enforced disk cap or crash-leftover sweep |
| Editable extraction mission | `/home/robert/.config/jaapje/mission/habit-mission.txt` | Administrator; read afresh each analysis run |

Private text, cookies, capability URLs, listening history and backups are sensitive. No application-level disk encryption is provided. Do not delete operational state to clear a dashboard alert: use the explicit repair operation and retain its conservative replay floor. Do not merge Testing state into Production.

Chromium reader profiles are removed after normal completion, but abrupt termination can leave private profiles behind. Scratch/cache is outside content-retention accounting: monitor its SSD usage and inspect abandoned files only with both instances and other reader processes stopped.

The tracked service configures `--conversation-recording-dir /mnt/ssd/jaapje/%i/recordings`
and `--conversation-recording-mount /mnt/ssd`; this makes the **Gesprekken** controls
available but does not enable recording. For a manual launch, the equivalent environment
variables are `JAAPJE_CONVERSATION_RECORDING_DIR` and
`JAAPJE_CONVERSATION_RECORDING_MOUNT`; CLI flags win. Both paths must be absolute and
the recording root must be below the real mounted SSD. Missing/unsafe storage refuses
recording, never falls back to SD. Do not enable before the user/other participants'
recording consent is settled. Audio is local caregiver diagnostics, not new learning input.

See [conversation inspection](docs/admin-panel.md#conversation-recording-and-inspection-117)
for the persisted switch, partial recordings, playback/download and independent retention.
Turning it off does not delete old recordings or stop canonical text logging. Conversely,
`--no-transcripts` disables text persistence/learning, not separately enabled audio.
Back up recording settings and private audio only under the intended retention/access policy;
backups/downloads are not deleted by the application's automatic retention.

Book cache pressure uses its independent configurable 80% filesystem cap and protection rules; newspaper narration has seven-day expiry. Neither policy deletes music, human memory or canonical progress. Source authorization is separate from file existence. Confirm account rights and the external Gemini text-processing/spending policy before real article generation.

Backups must retain hidden root markers, including `.habit-identities`, `.habit-analysis-initialized` and `.progress-initialized`, together with the external state directory. Empty habit topics do not mean operational state may be discarded. Known missing/corrupt initialized state refuses only the affected writes/publication until explicit repair.

### 5. Install the readiness gate and shared supervisor template

The tracked [deploy/xvf3800-startup.service](deploy/xvf3800-startup.service) is
shared by both instances of [deploy/jaapje@.service](deploy/jaapje@.service).
With both voice instances and all manual audio owners stopped:

```bash
sudo systemctl stop jaapje@production.service jaapje@testing.service
sudo install -m 0644 deploy/xvf3800-startup.service /etc/systemd/system/xvf3800-startup.service
sudo install -m 0644 deploy/jaapje@.service /etc/systemd/system/jaapje@.service
sudo systemd-analyze verify /etc/systemd/system/xvf3800-startup.service /etc/systemd/system/jaapje@.service
sudo systemctl daemon-reload
sudo systemctl enable xvf3800-startup.service
sudo systemctl restart xvf3800-startup.service
sudo systemctl status xvf3800-startup.service --no-pager
sudo journalctl -u xvf3800-startup.service -b --no-pager
```

Only readiness is enabled/started here, not either voice instance. Require
`active (exited)` and a verified-capture success in the journal before proceeding.
`Type=oneshot` with `RemainAfterExit=yes` runs once per boot; voice restarts do not
repeat DSP recovery. Both Testing and Production `Require` and order `After` this
same gate: readiness failure blocks either voice startup, with no bypass. It
needs no credentials or environment file, runs as `robert` with `audio`/`plugdev`,
requires the SSD mount, and has only the pre-created audio lock writable outside
its private temporary directory. USB/ALSA remain available.

The gate and both voice instances hold the same nonblocking
`/mnt/ssd/jaapje/audio.lock` for their entire process lifetime. Lock conflict exits
73 and readiness does not retry. The module itself does not acquire the lock:
any deliberate direct invocation must wrap it in the same `flock`, for example
with all audio owners stopped:

```bash
/usr/bin/flock --nonblock --no-fork --conflict-exit-code 73 /mnt/ssd/jaapje/audio.lock \
  /home/robert/jaapje/.venv/bin/python -m jaapje.xvf_startup \
  --xvf-host-path /home/robert/jaapje/tools/xvf3800/xvf_host \
  --tuning-config /home/robert/jaapje/configs/xvf3800-aec.txt
```

A direct run does not set systemd readiness; use the service for deployment.
Later explicit retries require stopping every audio owner first; see diagnosis
below. Do not restart the gate beneath a running assistant.

The voice template uses `Type=exec`, `Restart=always`, a five-second backoff and at most five starts per sixty seconds; no watchdog is configured. Explicit `systemctl stop` is maintenance, not a crash to restart. Admin restart exits only after orderly cleanup; a dropped HTTP connection is not evidence that a new process returned.

`ProtectSystem=strict`, read-only home and explicit `ReadWritePaths` limit writes to the selected instance, the pre-created shared audio lock and the dedicated `mission/` directory. Atomic mission editing needs a writable parent directory for same-directory temporary files and rename; granting write access to the file alone is insufficient. The sibling credential file, checkout and administrator music root stay read-only. Required writable paths must exist before startup; do not widen them to make a failure disappear. Raw USB/ALSA access remains available: `PrivateDevices=true` would break the hardware.

Mount ordering plus an explicit mount check prevent startup on an unmounted SSD. The common `flock` prevents Testing/Production overlap; lock conflict exits 73 without a retry loop. It does not coordinate arbitrary manual programs. Stop the service before using another audio harness.

The learning deployment explicitly enables the diagnostic SSD profile, not ordinary opt-in transcripts. `--no-transcripts` in a deliberate alternative service configuration disables persistence and extraction, not memory reads. Operational stdout/journal is separate from rich learning JSONL and can still contain generated/ASR text: restrict journal access and configure its own retention. A late SSD mount does not repair a failed writer in-place; inspect the cause and restart deliberately.

The tailnet interface is checked at panel startup. Missing/busy binding degrades panel health without exposing a public fallback or preventing voice. Starting Tailscale later may require a deliberate application restart to restore the panel.

## Testing

### 1. Reserve the device and run release checks

Schedule a maintenance/test window with the device's user. These commands stop the assistant and the check records three seconds of microphone audio in memory and plays a tone.

The smoke test selects the named XVF3800 for both input and output and uses the
application's full-duplex capture and callback-driven local playback, not ALSA's
default mono streams. After a five-second preparation window, say “Dit is een korte
microfoontest” once; three seconds of audio stay in memory, followed by two short
tones. No cloud connection or saved microphone recording is involved. Confirm that
the tones came from the intended speaker; callback completion alone is not hearing.

```bash
sudo systemctl stop jaapje@production.service jaapje@testing.service
cd /home/robert/jaapje
export PATH="$HOME/.local/bin:$PATH"
uv sync --locked --dev
task check
```

Require lint, strict type checking, pytest and the audio harness all to pass. The harness must finish with `HAL test geslaagd!`; a test count or device list alone is insufficient.

### 2. Check provider and local content prerequisites

Use the actual Passend Lezen source and account, not RSS, direct NRC/Trouw scraping, weekly spoken issues or guessed edition IDs. Verify both daily EKT publications through authoritative discovery; absence and failed discovery are different outcomes. Full text is obtained through the authorized Dedicon reader in headless Chromium; do not circumvent its encrypted resources.

Reserve private SSD space for both the personal DAISY download and its unpacked files during extraction. New books keep the original watermarked audio, source sidecars and navigation, not the ZIP. Existing cached books with ZIPs remain readable. After the whole download, archive integrity and navigation checks, playback can start with the first requested validated MP3. The remaining files are checked while listening. A seek or transition may wait for a check (`waiting_for_validation`). Only a fully checked copy is available offline. Failure or cancellation stops the affected copy; restart removes unconfirmed files rather than automatically redownloading. Check `pl_status` for the job and playback error before requesting another download.

Complete generated audio is required before each selected newspaper article starts. `accepted` is a job acknowledgment, not ready audio or evidence of audible playback. Reconcile uncertain remote lending/generation effects before any retry; do not consume monthly downloads while debugging an HTTP failure.

Import administrator-tagged FLAC/MP3/M4A-AAC files using the [music tag contract](docs/music-library.md). Verify the PCM2704 by configured name, not a remembered card index; no speech-speaker fallback is allowed. Check stored speed/volume settings explicitly: unsupported reading speed needs correction rather than silent clamping.

Every standalone CLI is a separate process, not remote control of a running voice instance. Keep the service stopped before opening audio from a CLI. Read-only provider checks and fake-output regressions can run unattended; account mutations, paid generation and physical acoustic trials need their own clear authorization and evidence.


### 3. Run the exact service and perform a voice trial

```bash
sudo systemctl start jaapje@testing.service
sudo systemctl status jaapje@testing.service --no-pager
sudo journalctl -u jaapje@testing.service -f
```

The target runtime starts in local wake listening, not an idle Live connection. Say “Jo Jaapje, hoe laat is het?” in one breath without pausing for the rising acknowledgement. `Wektoon` reports request and callback completion times from detection, not acoustic arrival. For `Onduidelijk begin`, verify the bundled `clarify.wav` asks “Sorry, wat zei je?” and accepts a reply without another wake. Silence should give the falling tone after six seconds without opening Live. `Activatie afgebroken` or `Activatie mislukt` indicates a failed activation requiring a fresh wake. Wait for local feedback to finish and listening to resume before the next independent trial. Stop journal following with Ctrl+C without stopping the service.

Use the single-owner acceptance gates rather than declaring success from a device list:

1. Observe no idle/pre-activation microphone uploads or standing Live session. Exercise healthy follow-ups, semantic end and inactivity after actual playback, then a fresh activation.
   With a paused book, newspaper or music, try a bare wake, a refusal, silence
   and an explicit acceptance separately. Verify no premature start and that the
   correct source actually resumes. During a slow music start, wake again;
   check that cancelled audio stays silent and `audio.capture_dropped` does not rise.
2. Exercise real book, Trouw, NRC and hi-fi selections, exact pause/resume/checkpoints, validated article generation and source/version identity. SDK cleanup must not clear newly authorized local content.
3. Follow [#71](https://github.com/rbrtrbrt/jaapje/issues/71) for conversational acoustic qualification and [#72](https://github.com/rbrtrbrt/jaapje/issues/72) for the one shared idle/reading/music qualification run. Historical gate logs do not establish physical silence.
4. Observe outage grace/cutoff/prerecorded output and bounded empty Live recovery probes. Recovery restores availability only; neither content nor an interrupted request resumes. Verify that restoration and repeat guidance both say “Jo Jaapje” without triggering a wake. Microphone input is excluded from detection during announcements; try a fresh wake after each finishes.
5. Over the tailnet browser, inspect real playback and logs, edit memory/preferences/mission, run analysis, and explicitly test restart and each diagnostic route. Diagnostics are audible and are never automatic acceptance.
6. Record actual build, device routes/levels, source/model, counts/timing and failures in the [release ledger](docs/memory-release-acceptance.md); link the single actual-Pi admin resource comparison rather than inventing thresholds.

Record the exact commit and result in the maintenance record. Do not save credentials or conversation contents in a public issue. Then stop Testing:

```bash
sudo systemctl stop jaapje@testing.service
sudo journalctl -u jaapje@testing.service -n 30 --no-pager
```

Require graceful cleanup; investigate timeouts/forced termination. Live allows
two seconds for the peer to acknowledge a WebSocket close before disconnecting
locally. A `Cleanup failed:` entry names the failing stage and error type;
check it even if systemd has already restarted the service. Leave Testing
disabled at boot.

## Production

### 1. Promote the tested release, not a different configuration

Use the same checkout/venv and shared unit tested above. Do not change models, prebuffer, gate, devices, hardware tool or logging policy during promotion. Production uses `/mnt/ssd/jaapje/production`, not Testing's state.

```bash
sudo systemctl stop jaapje@testing.service
sudo systemctl disable jaapje@testing.service
mountpoint --quiet /mnt/ssd
git -C /home/robert/jaapje rev-parse HEAD > /mnt/ssd/jaapje/production/release-commit
sudo systemctl enable --now jaapje@production.service
sudo systemctl status jaapje@production.service --no-pager
sudo journalctl -u jaapje@production.service -n 50 --no-pager
```

With the user present and fresh explicit approval, repeat the selected physical acceptance scenarios using Production state. Its authorized cache may be empty because state is separate. Confirm scheduled cold-start behavior with the SSD mounted, readiness enabled and only the Production voice instance enabled. Do not reboot or play/record audio on an in-use device without arranging it first. Record readiness logs, capture success and the actual reboot result; a successful manual readiness run alone does not prove prevention at boot.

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

A repeated startup failure eventually hits the restart limit. Inspect the actual cause: missing SSD, credentials, model/quota, USB permissions, firmware/hash/settings or capture/convergence failure need their named remedy. Do not disable safety checks. Internet/requested-or-active-Live failures use the non-resetting two-minute grace/suspension policy; provider authentication, TTS, file and habit errors remain service-local. Restored connectivity never replays instructions or resumes content. There is no UPS: abrupt power loss still risks hardware/filesystem damage even with bounded software checkpoints. Calls, radio, physical controls, offline commands and automatic headphone switching are not installed R1 dependencies.

### 3. Diagnose or explicitly retry hardware readiness

Inspect the shared gate before retrying voice:

```bash
sudo systemctl status xvf3800-startup.service --no-pager
sudo journalctl -u xvf3800-startup.service -b --no-pager
```

`active (exited)` records a successful earlier probe, not continuous hardware
monitoring. A later runtime capture failure still fails the runtime's read-only
preflight. A failed gate blocks both voice instances; restarting voice is not a
remedy for failed hardware readiness. Diagnose lock contention (exit 73), missing
mount/permissions, pinned binary/firmware/static mismatches, snapshot/restore
readback errors or final capture failure from its journal. Correct the named
cause; do not weaken checks or add unattended watchdog resets.

For an explicit new readiness attempt, stop both instances **and all manual audio
owners** first. If DSP recovery failed, physically power-cycle the microphone as
described above before this retry; a USB authorization toggle is not a substitute.

```bash
sudo systemctl stop jaapje@production.service jaapje@testing.service
sudo systemctl reset-failed xvf3800-startup.service
sudo systemctl restart xvf3800-startup.service
sudo systemctl status xvf3800-startup.service --no-pager
sudo journalctl -u xvf3800-startup.service -b -n 100 --no-pager
```

This retry starts no voice/cloud process. Only after verified readiness, explicitly
start the selected voice instance if that is the intended maintenance outcome.
There is no periodic recovery job or reboot loop.

## Updates and rollback

The shared checkout/venv must only be changed while **both instances are stopped**. Never run `git pull`, `uv sync` or edit code beneath a live process. Disable Production during the update so an accidental reboot cannot start unaccepted code; promotion re-enables it.

1. Arrange downtime, stop both instances, record the old revision and back up stopped Production state:

   ```bash
   sudo systemctl disable --now jaapje@production.service
   sudo systemctl stop jaapje@testing.service xvf3800-startup.service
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

3. Repeat **Common preparation step 5** to install/verify both matching units, reload systemd and explicitly rerun readiness with all audio owners stopped, then **Testing** and **Production**. Do not reuse `active (exited)` readiness from the previous release. Production state remains in place; never replace it with Testing state.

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

   Restore the matching supervisor/configuration too. For a release with boot readiness, repeat **Common preparation step 5** so both matching units are installed/verified, systemd is reloaded and readiness is rerun before acceptance and Production promotion (including `enable --now`). Never leave a new gate pointing at a rolled-back checkout without its startup module.

   If deliberately rolling back to a release that predates this gate, keep all audio owners stopped: reinstall that release's `jaapje@.service`, disable/stop `xvf3800-startup.service`, remove only `/etc/systemd/system/xvf3800-startup.service`, verify the restored voice template and run `systemctl daemon-reload` before its own documented acceptance. This explicitly removes boot recovery as part of the old-release rollback; it is not a way to bypass failed readiness on the current release.

   Keep the failed state private for diagnosis; remove old backups only under an explicit retention decision.
