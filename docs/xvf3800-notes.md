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

**~~Open question the research didn't resolve:~~ SETTLED 2026-08-05 — the JST
port is not the problem.** The question was whether the JST speaker output is
fed from the same internal signal the `AUDIO_MGR_*` routing controls, or
whether it bypasses the audio-manager mux entirely. Measured answer: the
far-end reference is derived from the **USB playback stream**, independently of
which physical output drives the speaker, so the JST wiring never mattered.
What starved the AEC was a single control parameter — see
"`I2S_DAC_DSP_ENABLE` — the root cause" below. **No hardware change is needed;
the speaker can stay on JST.**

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
- **Permissions (measured 2026-08-05).** The raw USB node is root-only by
  default, so `xvf_host` fails with *"Failed to open device"* as an ordinary
  user. Fixed by `scripts/99-xvf3800.rules` (`MODE="0660" GROUP="plugdev"`),
  installed by `setup-pi.sh`. Use the udev rule rather than `sudo` — an
  apply-on-boot unit or the jaapje service itself cannot escalate.
- **Discovery/scripting:**
  - `xvf_host --list-commands` — enumerate every control command. 218 lines on
    firmware 2.0.9; the authoritative list of what this build actually exposes.
  - `xvf_host --dump-params` — read every current parameter value. ⚠️ **It
    aborts partway through**, at `SERIAL_NUMBER` with
    `control_ret_t error 65, SERVICER_WRONG_COMMAND_ID`, yielding only ~34
    parameters. Treat its output as a fragment, not a full dump, and read the
    parameters you care about individually.
  - `xvf_host --execute-command-list <file>.txt` — replay a saved sequence of
    commands. ⚠️ **Do not use it for a list of this length.** Two measured
    limitations: it **rejects comment lines** (`Command # does not exist`), and
    it **overruns the device's control queue** part-way through — reproducibly
    at around the twelfth write, failing with `control_ret_t error 68,
    SERVICER_QUEUE_FULL` and aborting, which leaves the DSP half-configured.
    `setup-pi.sh` therefore applies `configs/xvf3800-aec.txt` one command at a
    time with a short pause, which also lets that file carry comments and lets
    a failure name the command that failed. `xvf_host` does exit non-zero (68)
    on the error, so it is at least detectable.
- **Direct-from-Python alternative (USB only):** the USB device can also be
  driven straight from Python via `pyusb` vendor control transfers
  (`usb.core.Device.ctrl_transfer` with `CTRL_TYPE_VENDOR` /
  `CTRL_RECIPIENT_DEVICE`, `wValue` = command ID, `wIndex` = resource ID, a
  100,000ms timeout), with no `xvf_host` binary involved at all. Seeed
  documents this specifically for LED control, but it's a general mechanism.
  *(high confidence)*

**Persistence — SETTLED 2026-08-05: parameters DO persist.** Measured, not
inferred. `SAVE_CONFIGURATION 1` writes the current writable parameters to
flash, and they survive USB re-enumeration: `I2S_DAC_DSP_ENABLE 0` was saved,
the cable was physically unplugged and re-plugged, and the value read back
unchanged along with every other tuned parameter. Independent corroboration:
`AEC_ASROUTGAIN 5.0` and `PP_AGCGAIN 10.0`, written during the abandoned
2026-08-03 session, were still live on the device two days and many reboots
later.

Spike #22's §3.1 claim that "`SAVE_CONFIGURATION` did not persist across USB
re-plug" is **withdrawn** — that observation is confounded by a firmware
re-flash performed in the same session, which does reset the configuration.

Practical consequence: no reapply-on-boot script is required for correctness.
`configs/xvf3800-aec.txt` is still committed and still applied by
`setup-pi.sh`, because config that lives only in a chip's flash is
unreproducible after a board swap — but it is a reproducibility measure, not a
correctness one.

⚠️ **A firmware re-flash resets saved configuration.** Re-apply the command
list after any `dfu-util` run.

### About `configs/xvf3800-aec.txt`

`--execute-command-list` **rejects comment lines** (`Command # does not exist`),
so the file is bare commands and its documentation lives here.

Its purpose is to reproduce *exactly the device state under which C2 was
measured* — not to express an idealised configuration. That distinction
matters, because the state includes parameters nobody has vetted:

- **The fix**: `I2S_DAC_DSP_ENABLE 0`. Everything else is context.
- **Asserted defaults**: `AUDIO_MGR_SYS_DELAY 12`, `REF_GAIN 8.0`,
  `MIC_GAIN 90`, `SHF_BYPASS 0`, `PP_ECHOONOFF 1`, `PP_DTSENSITIVE 0`, and both
  output muxes. These were already at these values and were *not* tuned; they
  are pinned so a re-flashed or replacement board lands in the same state.
  `AUDIO_MGR_OP_R 7 3` in particular must not be left at the category-0
  silence Seeed's table calls the right-channel default, or the app loses its
  ASR feed.
- ⚠️ **Unvetted leftovers**: `PP_AGCONOFF 1`, `PP_AGCMAXGAIN 10.0`,
  `PP_AGCGAIN 10.0`, `AEC_ASROUTGAIN 5.0`. These were written by the abandoned
  2026-08-03 session while chasing output volume, and they were live during the
  passing C2 measurement. They are included **because omitting them would make
  the file reproduce a state that was never measured** — not because they are
  known good. Seeed's defaults are `64.0` / `2.0` / `1.0`. Re-measuring with
  those restored is the first job of spike #22 §6 Phase C; `AEC_ASROUTGAIN`
  needs care, since lowering it makes the ASR feed quieter and may affect
  recognition.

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

### Timing (measured 2026-08-05)
- `AUDIO_MGR_SYS_DELAY` — `int32`, *"Delay, measured in samples, that is
  applied to the reference signal before passing to SHF algorithm"* (verbatim
  from `--list-commands` on firmware 2.0.9). Live value on this board: **`12`**,
  Seeed's shipped default, never modified. The refuted range (-64..256) and
  alternate default (-32) remain unconfirmed — `--list-commands` does not
  publish bounds for this parameter, unlike the `PP_*` family. **It has not
  needed tuning:** with the reference path fixed, the echo margin is already at
  the noise floor at the default of 12.

### Suppression/AGC tuning (ranges measured 2026-08-05 via `--list-commands`)
- `PP_DTSENSITIVE` — `int32`, tradeoff between echo suppression and
  double-talk performance. Lower prefers echo suppression. **Valid range
  `[0..5, 10..15]`** — a two-digit value additionally engages a near-end
  speech detector. Live value on this board: **`0`**, i.e. already biased
  fully toward suppression, which is the direction spike #22 §1.1 wants.
- `PP_FMIN_SPEINDEX` — Seeed default `1300.0`, live value `1300.0`. Range
  `[0.0..7999.0]`.
- `PP_AGCMAXGAIN` / `PP_AGCGAIN` — range `[1.0..1000.0]` each. Seeed defaults
  `64.0` / `2.0`; **live values are `10.0` / `10.0`** and `AEC_ASROUTGAIN` is
  **`5.0`** (Seeed default `1.0`). These three are *not* factory values — they
  are leftovers from the abandoned 2026-08-03 session's attempts to raise
  output volume, saved to flash. They are untuned relative to a working
  reference path and are the obvious first candidates for §6 Phase C.
- `SHF_BYPASS` (`0` = AEC active) and `PP_ECHOONOFF` (`1` = echo suppression
  on) — neither appears in the vendor docs consulted during the research pass,
  but both exist and are the fastest way to confirm the canceller is even
  enabled. Both are correct on this board.
- `AEC_AECCONVERGED` (read-only) and `AEC_SPENERGY_VALUES` (per-beam speech
  energy, a VAD-like signal) also exist and may be useful for barge-in work.

### `I2S_DAC_DSP_ENABLE` — the root cause (measured 2026-08-05, high confidence)

**This one parameter is why hardware AEC never worked. Its sense is the
opposite of what it reads like.**

Firmware description: *"Indicates if the DAC performs DSP on the far-end
reference signal. If enabled (1), use the I2S signal as input to the audio
pipeline, even in the UA configuration."*

Read it carefully: `1` does not mean "enable the reference". It means **take
the reference from I2S**. This board has nothing feeding I2S — the speaker
hangs off the JST connector driven by the onboard amp — so `1` points the
echo canceller at a dead input and it cancels against silence.

Measured, with the mux debug tap and a mic tap as a methodology control:

| `I2S_DAC_DSP_ENABLE` | cat 4 (far end raw) | cat 12 (what the SHF cores get) |
|---|---|---|
| `1` | −120.00 dBFS (digital silence) | −120.00 dBFS (digital silence) |
| `0` | −27.27 dBFS | −9.20 dBFS |

Resulting echo margin on the ASR channel, 30 s of playback, audible output
confirmed by ear:

| `I2S_DAC_DSP_ENABLE` | echo margin | verdict |
|---|---|---|
| `1` | +15.40 dB | no useful cancellation |
| `0` | **−0.23 dB** | residual echo *at* the noise floor — §2 C2 met |

**Set it to `0` on this board.** The abandoned 2026-08-03 session set it to `1`
and saved that to flash, which is why every subsequent attempt failed: the
device was actively configured to starve its own echo canceller.

### Other I2S controls
- `I2S_INPUT_PACKED` (read/write) — packed input mode on I2S/USB channels.
  Live value `AUDIO_MGR_OP_PACKED 0 0` (unpacked).
- `I2S_INACTIVE` (read-only) — 0 = active. **Reads `0` on this board even when
  the reference is dead**, so it is *not* a usable proxy for "is the AEC
  getting a reference". Only the category-12 tap answers that.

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

**Concrete diagnostic — now automated.** `scripts/aec_probe.py compare-taps`
walks categories 4/5/10/12 and reports the level on each, restoring the mux
afterward. **This board's baseline is `AUDIO_MGR_OP_R 7 3`** (AEC residual /
ASR output for beam 3) — *not* the category-0 silence that Seeed's own table
calls the right-channel default. Restore to `7 3`, not to `0 0`, or the app
loses its ASR feed.

The survey includes mic taps (categories 3 and 6) as a **methodology control**.
Without them, "every reference tap is silent" is unfalsifiable — a broken tap
technique looks identical to a dead reference path. Do not skip them.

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
2. ~~"All control parameters are volatile and reset via a `REBOOT` command"~~ —
   **now settled empirically, 2026-08-05: false.** Parameters saved with
   `SAVE_CONFIGURATION` persist to flash across USB re-plug. See the
   persistence section above.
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

## Open questions — status after 2026-08-05

- ~~Does the JST speaker port carry the same audio-manager-controlled signal?~~
  **Resolved.** Irrelevant: the reference derives from the USB playback stream,
  not from whichever physical output drives the speaker. No hardware change
  needed.
- ~~Does `AUDIO_MGR_SYS_DELAY`'s 3.5mm-jack fix transfer to JST, and what
  value?~~ **Moot for now.** At the default `12`, with the reference path
  fixed, residual echo already sits at the noise floor. Revisit only if Phase C
  needs more.
- ~~Do control parameters survive a reboot/USB replug?~~ **Resolved: yes**,
  they persist to flash. Note that a *firmware re-flash* does reset them.
- **Still open — ALSA card index is not stable.** After a USB re-plug the
  ReSpeaker moved from `card 2` to `card 1`. Anything that hardcodes `hw:2,0`
  or `--input-device 2` (`setup-pi.sh`, the documented `task start`
  invocation) will target the wrong device after an unattended re-plug or
  power cut. Select the device by *name* instead — `aec_probe.py` already
  does. This bears directly on spike #22 §1.2 ("the device must come up
  correct after a power cut without a caregiver touching anything").
- **Still open** — no third-party project (Pi voice assistant,
  HA/ESPHome/Wyoming satellite) with a documented working AEC config was
  found; if one turns up it would be the first non-vendor cross-check here.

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
