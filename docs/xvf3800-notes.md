# XVF3800 Reference Notes

## Purpose and context

This document captures what a deep-research pass (2026-08-02, `/deep-research`,
98 agents across search/fetch/adversarial-verify/synthesis) found about
programming and configuring the Seeed Studio ReSpeaker XVF3800 (XMOS XVF3800
4-mic array). It is written broader than the original AEC question — spike #22
(AEC barge-in, [spike-execution-plan.md](spike-execution-plan.md)) is the
immediate driver, but the control protocol, firmware, and GPIO/LED material
here will matter for other hardware spikes too (notably #11, hardware buttons
and rotary encoder).

**Provenance and confidence.** Every surviving claim below traces back to
XMOS's own user guide (`XM-014888-PC`, dated 2024-10-29, still current as of
this research) or to Seeed's own wiki/GitHub repo — i.e. this is a
single-vendor-ecosystem picture with no independent third-party cross-check.
Claims are marked **high** or **medium** confidence based on how the
adversarial verification (3 independent skeptics per claim, need 2/3 votes to
survive) landed. A short list of claims that were checked and **rejected** is
kept at the bottom — treat those as "looked plausible, don't rely on them,"
not as settled facts.

**What this research did *not* find**, despite explicitly looking: no
real third-party project (Raspberry Pi voice assistant, Home
Assistant/ESPHome/Wyoming satellite, generic ALSA setup) documenting its
actual ALSA/device-tree configuration for AEC on the XVF3800. If you find one
later, it's worth updating this doc.

---

## Current physical setup (as of 2026-08-02)

- ReSpeaker XVF3800 USB 4-Mic Array, firmware `respeaker_xvf3800_usb_dfu_firmware_v2.0.9.bin`
  (flashed by [scripts/setup-pi.sh](../scripts/setup-pi.sh), VID:PID `2886:001a`).
- **Speaker is connected to the board's JST connector.** That's the audio
  output actually in use.
- **Nothing is connected to the 3.5mm jack.**
- **The PCM2704 USB DAC is disconnected from the Pi.** It was connected
  during an earlier attempt at getting AEC working, but never had a speaker
  attached to it — so it was never a live audio path.

This matters because it rules out the failure mode I originally flagged
(TTS audio going out a DAC the XVF3800 never sees). With the PCM2704 out of
the loop entirely, audio only has one place to go: through the XVF3800's own
USB playback interface, out its own DAC, to the JST speaker.

**Open question the research didn't resolve:** whether the JST speaker output
is fed from the same internal signal the `AUDIO_MGR_*` routing controls (in
which case everything below applies directly), or whether it's a separate
fixed analog path off the board's onboard amp that bypasses the audio-manager
mux entirely. Seeed's documented `AUDIO_MGR_SYS_DELAY` fix for "poor AEC with
a speaker on the 3.5mm jack" (below) is written specifically about the jack —
it may or may not transfer to the JST port unchanged. This is worth checking
against Seeed's XVF3800 hardware/pinout wiki page (not covered by this
research pass) before assuming the same tuning applies, and is the kind of
thing the debug-tap technique below can help settle empirically.

---

## Control protocol

Everything on this chip — AEC included — is configured through **runtime
control commands**, not firmware rebuilds.

- **Tool:** `xvf_host` (compiled binaries per-platform), or Seeed's Python
  reimplementation `xvf_host.py` (pyusb-based, same command set). Prebuilt
  `xvf_host` binaries ship for `linux_x86_64` / `mac_x86_64` / `mac_arm64` /
  `rpi` / `win32` from XMOS; Seeed's own repo redistributes a slightly
  different platform set (`jetson` / `linux_x86_64` / `mac_arm64` /
  `rpi_64bit` / `win32`) — folder names differ between the two, don't assume
  XMOS's doc and Seeed's repo use identical paths. *(high confidence)*
- **Transport:** selected with `-u/--use` — `usb` (default), `i2c`, or `spi`
  — and must match what's compiled into the currently-running firmware. USB
  firmware only speaks USB control; I2S firmware only speaks I2C/SPI control.
  *(high confidence)*
- **Device identity:** USB VID `0x2886` / PID `0x001A` (matches what
  `scripts/setup-pi.sh` already checks for).
- **Discovery/scripting:**
  - `xvf_host --list-commands` — enumerate every control command.
  - `xvf_host --dump-params` — read every current parameter value off the
    live device.
  - `xvf_host --execute-command-list <file>.txt` — replay a saved sequence
    of commands, i.e. a scriptable way to apply/restore a full tuned
    configuration without touching firmware. *(high confidence, verbatim
    match to primary docs)*
- **Direct-from-Python alternative (USB only):** the USB device can also be
  driven straight from Python via `pyusb` vendor control transfers
  (`usb.core.Device.ctrl_transfer` with `CTRL_TYPE_VENDOR` /
  `CTRL_RECIPIENT_DEVICE`, `wValue` = command ID, `wIndex` = resource ID, a
  100,000ms timeout), with no `xvf_host` binary involved at all. Seeed
  documents this specifically for LED control, but it's a general mechanism.
  *(high confidence)*

**Persistence across reboot/reset — genuinely uncertain, do not assume
either way.** The XMOS docs appear to describe a `REBOOT` command and
volatile parameter behavior, but that specific claim (all params reset to
firmware default on any reset) was explicitly **refuted** during adversarial
verification (0-3 vote) — the source material didn't actually support it as
read. This is directly relevant to spike #22's acceptance criterion ("DSP
configuration persists across reboots and USB re-plugs") — **don't assume
you need a reapply-on-boot script, but don't assume you don't, either.**
Test empirically: set a non-default parameter, power-cycle, `--dump-params`,
compare.

---

## AEC-relevant parameters

Grouped by what they actually do, not alphabetically — this is the "what do
I actually turn" map.

### Reference/mic gain staging (high confidence)
- `AUDIO_MGR_REF_GAIN` — gain applied to the reference signal before it
  reaches the echo-cancellation (SHF) cores. Seeed's shipped default on this
  board is `8.0` (not the XMOS baseline default).
- `AUDIO_MGR_MIC_GAIN` — microphone input gain. Seeed ships `90`.
- `AEC_FAR_EXTGAIN` — a separate float, in dB, applied externally to the
  far-end reference signal (e.g. to tell the AEC about host-side volume
  attenuation it wouldn't otherwise know about).

### Timing (high confidence claim that the parameter exists and does this;
**exact numeric range/default explicitly refuted, see below**)
- `AUDIO_MGR_SYS_DELAY` — delay applied to the reference path to
  time-align it with the mic path before the AEC does its thing. This is
  Seeed's documented fix for poor AEC when the output has meaningful
  amp/DAC latency (their own example is the 3.5mm jack). Seeed's shipped
  default value on this board is `12`. **The specific numeric range (-64 to
  256 samples) and alternate default (-32) that turned up during research
  were checked and rejected by adversarial verification — don't trust those
  two numbers specifically, only the parameter's existence and purpose.**

### Suppression/AGC tuning (high confidence, from Seeed's shipped defaults)
- `PP_DTSENSITIVE` — double-talk sensitivity; Seeed's note is to adjust this
  for stronger echo suppression in conference-style use.
- `PP_FMIN_SPEINDEX` (Seeed default `1300.0`), `PP_AGCMAXGAIN` (`64.0`),
  `PP_AGCGAIN` (`2.0`), `AEC_ASROUTGAIN` (`1.0`) — factory-tuned AGC/output
  values shipped on this board specifically, differing from XMOS baseline
  defaults.

### I2S-specific reference-path controls (medium confidence — split 2-1 vote)
- `I2S_DAC_DSP_ENABLE` (read/write) — whether the incoming I2S signal is
  used as pipeline input (i.e. as the AEC reference), reportedly relevant
  even in USB-transport configuration.
- `I2S_INPUT_PACKED` (read/write) — packed input mode on I2S/USB channels.
- `I2S_INACTIVE` (read-only) — whether the I2S interface is actually
  exchanging samples (0 = active, 1 = inactive). Useful as a first-pass
  sanity check that *something* is on the I2S line at all.

---

## The reference signal and audio routing — the part that actually breaks

**The pipeline is mono, and by default the AEC treats the LEFT channel
(I2S channel 0) as the far-end reference.** Anything on the right channel
is ignored for reference purposes; if you feed stereo speakers, both
physically play the left channel. The reference must not be clipped.
*(high confidence, cross-corroborated by both the XMOS datasheet and
Seeed's own USB-variant README)*

A notable, slightly-less-certain sub-point (2-1 vote, not unanimous): both
the XMOS datasheet and Seeed's USB README describe the reference as
arriving "over I2S, post sample-rate conversion" — worded identically to
how the I2S-variant hardware is described — implying that **even on the
USB board, playback audio gets internally bridged through an I2S-like path
before it reaches the AEC.** Treat this as likely-true-but-not-confirmed.

**Debug tap mechanism — this is the actual diagnostic tool.** Output
routing is controlled by `AUDIO_MGR_OP_L` / `AUDIO_MGR_OP_R`, each taking a
`(category, source)` integer pair. This mux doubles as a way to expose
internal pipeline signals — including the reference the AEC actually
sees — onto a capture channel you can record with `arecord`:

| category | what it exposes |
|---|---|
| 4 | raw far-end reference, over I2S, post sample-rate-conversion |
| 5 | reference + system delay applied |
| 6, source 3 | recommended "auto-select" beam (this is roughly the current default-ish output) |
| 7 | AEC residuals |
| 12 | amplified reference with gain + system delay — **the exact signal handed to the SHF (echo-canceller) cores** |

Examples from the docs: `AUDIO_MGR_OP_L 1 3` routes the left output to the
4th raw mic; `AUDIO_MGR_OP_L 8 0` restores the default; `AUDIO_MGR_OP_R 5 0`
is literally a documented reference-debugging example.

**Concrete diagnostic:** `xvf_host AUDIO_MGR_OP_R 12 0`, then `arecord` the
right channel while TTS is playing. Silence means the reference genuinely
isn't reaching the AEC — a routing/wiring problem, not a tuning problem, and
no amount of AEC_*/AGC adjustment will fix it. Audio present means you can
inspect level and timing directly instead of guessing. Remember to restore
the default mux afterward (`AUDIO_MGR_OP_R` back to its original value) —
and per the persistence uncertainty above, verify whether that restoration
needs to happen again after every power cycle.

**Convergence (high confidence, near-verbatim match to XMOS's
troubleshooting section):** the AEC needs several seconds of *live* reference
audio after startup to converge on a room transfer-function estimate. Before
convergence it over-suppresses near-end speech — this can look exactly like
"AEC is on but doing nothing useful." Small environmental changes
(a window opening, volume changes) are auto-tracked without intervention.
Two things force a full reconvergence: resetting the device, and physically
moving the loudspeaker (the datasheet separately notes that moving the *mic
array itself* auto-reconverges — moving the *speaker* needs a manual reset).
Practical translation: after any change to speaker position/setup, power-cycle
and let it hear several seconds of continuous TTS audio before judging
whether AEC works.

### Relevant existing code

[`src/jaapje/audio.py:91-102`](../src/jaapje/audio.py#L91-L102)
(`mono_to_stereo`) already duplicates the mono TTS PCM into both stereo
channels before playback — so channel 0 (left) does carry a valid signal by
construction, which is good news for the "is the reference even present"
question specifically.

Don't confuse this with the *capture* side:
[`AGENTS.md:49`](../AGENTS.md#L49) and
[`audio.py:325-329`](../src/jaapje/audio.py#L325-L329) describe taking
**channel 1 (ASR)** out of the XVF3800's 2-channel USB *input* — that's
selecting which processed-mic output to use for recognition, a completely
different signal from the playback-side reference channel discussed above.
Don't let "channel 1" and "channel 0" collide in your head across these two
unrelated data directions.

The AEC barge-in work in AGENTS.md is explicitly a software workaround
("gates mic capture off while `is_playing()`") standing in for hardware
AEC that isn't wired up yet — this doc is what closes that gap.

---

## Firmware variants and updates

Three firmware families, each with **mutually exclusive** DFU transport —
this is a common trap, not a config option:

- **USB firmware** (what's currently flashed) — USB DFU only. 2-channel
  16kHz/32-bit build (`respeaker_xvf3800_usb_dfu_firmware_v2.0.x.bin`) and a
  6-channel variant that adds the 4 raw mic channels alongside the 2
  processed ones — useful if you ever want raw per-mic access for custom
  beamforming/DOA experiments.
- **I2S firmware** — I2C DFU only. Meant for microcontroller hosts (e.g.
  XIAO ESP32S3), includes a dedicated 48kHz "I2S-master" build aimed at Home
  Assistant integration. Relevant only if a future phase moves off USB (e.g.
  a lower-power satellite design) — not applicable to the current Pi-USB
  setup.
- **Safe Mode / factory-partition firmware** — supports **both** USB DFU and
  I2C DFU, for recovery. If a board gets bricked, this is the path back,
  regardless of which family it was running.

Flashing: `sudo dfu-util -R -e -a 1 -D /path/to/firmware.bin` against the
XMOS USB-C port (physically next to the 3.5mm jack), DFU device `2886:001a`
— matches `scripts/setup-pi.sh` exactly. Binaries live in the repo's
`xmos_firmwares/{usb,i2s}/` tree; **must be `git clone`d or downloaded as a
release ZIP — GitHub's "save file as" on the raw blob corrupts the binary.**
Worth a note in `setup-pi.sh` if that script's `curl` ever moves away from
raw.githubusercontent.com raw-blob URLs.

---

## GPIO / LED control (relevant to later phases, not AEC)

Not part of the AEC question, but discovered along the way and likely to
matter for spike #11 (hardware buttons and rotary encoder) and any future
status-indication feature:

- `LED_COLOR`, `LED_BRIGHTNESS` — control the board's onboard WS2812
  LEDs directly over the same USB control channel as everything else.
- `GPI_READ_VALUES` / `GPO_READ_VALUES` / `GPO_WRITE_VALUE` — read GPIO
  inputs and read/write GPIO outputs through `xvf_host`/`xvf_host.py`,
  Seeed-specific extensions on top of the XMOS base command set.

These are all reachable through the exact same control mechanism as the AEC
parameters above — no separate library or protocol needed if buttons/LEDs
end up wired through the XVF3800 rather than the Pi's own GPIO header.

---

## Explicitly refuted — checked and rejected, don't resurrect these

These looked plausible enough to extract from a source page but failed
adversarial verification (majority of 3 independent skeptics voted "not
actually supported by the source"). Listed so a future research pass or a
tired 2am debugging session doesn't re-introduce them as fact:

1. `AUDIO_MGR_SYS_DELAY` range **-64 to 256 samples**, default **-32** — the
   parameter is real (see above), these specific numbers are not confirmed.
2. "All control parameters are volatile and reset via a `REBOOT` command" —
   unconfirmed either way; test empirically, see persistence note above.
3. `DOA_VALUE`, `AEC_MIC_ARRAY_GEO`, `LED_COLOR`/`LED_BRIGHTNESS` as
   commands confirmed exposed over the USB control channel via
   `xvf_host.py` — LED_* are separately confirmed via a different source
   (see GPIO/LED section above); this specific claim bundling all four
   together as verified was rejected.
4. "I2S variant runs at 16kHz / 2ch / 32-bit" as a blanket statement — false
   as stated; sample rate depends on the specific firmware build (the
   Home Assistant `i2s_master` build is 48kHz, contradicting a blanket
   16kHz claim).
5. "XMOS's control-command appendix is the *sole* authoritative command
   list, Seeed only adds LED/GPIO extensions" — the actual command surface
   and its authoritative source is more entangled than that framing
   suggests (e.g. `AUDIO_MGR_OP_L/OP_R` appear to be documented on both
   sides); don't assume one source is complete on its own.

---

## Open questions worth resolving before/while doing spike #22

- Does the JST speaker port carry the same audio-manager-controlled signal
  the debug-tap technique above assumes, or is it a fixed separate analog
  path? (See "Current physical setup" above.)
- Does `AUDIO_MGR_SYS_DELAY`'s documented 3.5mm-jack fix transfer to the JST
  output, and if so, what value actually compensates its latency? (Seeed's
  `12` default may or may not be right for this specific speaker.)
- Do control parameters survive a reboot/USB replug, or does spike #22 need
  a reapply-on-boot step? (Directly gates one of spike #22's stated
  acceptance criteria.)
- No third-party project (Pi voice assistant, HA/ESPHome/Wyoming satellite)
  with a documented working AEC config was found — if one turns up later,
  it would be the first non-vendor cross-check of anything in this doc.

---

## Sources (primary, single-vendor ecosystem)

- https://www.xmos.com/documentation/XM-014888-PC/html/doc/user_guide/index.html
- https://www.xmos.com/documentation/XM-014888-PC/html/modules/fwk_xvf/doc/user_guide/AA_control_command_appendix.html
- https://www.xmos.com/documentation/XM-014888-PC/html/modules/fwk_xvf/doc/user_guide/03_using_the_host_application.html
- https://www.xmos.com/documentation/XM-014888-PC/html/modules/fwk_xvf/doc/user_guide/02_setting_up_the_hardware.html
- https://www.xmos.com/documentation/XM-014888-PC/html/modules/fwk_xvf/doc/user_guide/04_tuning_the_application.html
- https://wiki.seeedstudio.com/respeaker_xvf3800_introduction/
- https://wiki.seeedstudio.com/respeaker_xvf3800_python_sdk/
- https://wiki.seeedstudio.com/respeaker_xvf3800_xiao_record_playback/
- https://wiki.seeedstudio.com/respeaker_xvf3800_xiao_gpio/
- https://wiki.seeedstudio.com/respeaker_xvf3800_xiao_home_assistant/
- https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY
- https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/blob/master/host_control/README.md
- https://github.com/formatBCE/Respeaker-XVF3800-ESPHome-integration (fetched but yielded no surviving AEC-specific claims)
- https://community.home-assistant.io/t/respeaker-xmos-xvf3800-esphome-integration/927241 (forum, fetched but yielded no surviving claims)
