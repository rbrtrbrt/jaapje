# Spike Execution Plan

**Created**: 2026-06-14  
**Context**: PRD #1 shipping phases (R18), current open spike issues

## Dependency Graph

```
Phase 0 (Skeleton)
  ├── #7  LiveKit wake word          ← FOUNDATIONAL (nothing works without it)
  ├── #3  Gemini Live session resumption
  ├── #22 AEC barge-in                 ← enables interruptible UX
  └── #11 Hardware buttons             ← can run parallel to #22

Phase 1 (Radio + Chat)
  └── #9  Radio stream buffering       ← gate for Phase 1

Phase 2+3 (Books + Newspapers)         ← share the same foundation
  ├── #12 Agent Browser domain JS      ← prerequisite for BOTH
  └── #4  Newspaper scraping           ← depends on #12

Phase 4 (Phone)                        ← independent track
  ├── #5  Bluetooth HFP
  └── #6  USB tethering

Cross-cutting
  └── #13 Responsive admin panel       ← incremental, non-blocking
```

## Critical Path

The minimum path to ship through Phase 3 (Newspapers):

```
#7 → #3 → #22 → #9 → #12 → #4
```

Phase 4 (Phone) is an independent track that can run in parallel once #3 clears. Admin panel (#13) is built incrementally alongside all phases.

## Execution Order

### 1. #7 Porcupine Wake Word Detection

**Priority**: Highest. No wake word = no device.

Blocks: Everything (Phase 0 gate).

Acceptance criteria:

- False-positive and false-negative rates measured in noisy home environment
- Latency from spoken wake word to activation signal documented
- Baseline measured for success metric R6 (wake word recognition rate)
- Recommendation: stick with Porcupine or switch engine

Rationale for first: The wake word is the entire activation mechanism. If Porcupine can't reliably detect "Jaapje" on Pi hardware, the architecture needs fundamental rethinking before any other spike has value.

---

### 2. #3 Gemini Live Session Resumption

**Priority**: Very high. Validates the core conversation model.

Blocks: Agent session lifecycle design, all downstream conversation features.

Acceptance criteria:

- `GoAway` event payload captured and understood
- Context continuity across session boundaries tested
- Tool-call state continuity assessed
- Recommendation: built-in / manual reconstruction / redesign

Rationale for second: After the wake word activates the device, the Gemini session is the next link in the chain. If sessions can't be meaningfully resumed after the 15-minute limit, the conversational model needs a different design — and every feature built on top of it (radio, books, newspapers, phone) inherits that constraint.

---

### 3. #22 AEC Barge-in

**Priority**: High. Enables interruptible voice UX.

Blocks: Removal of software turn-gating, natural conversation flow.

Acceptance criteria:

- User interrupts Jaapje mid-speech with a new command
- No false self-interruptions (speaker output mistaken for user speech)
- DSP configuration persists across reboots and USB re-plugs
- Software turn-gating removed from `audio.py` and `agent.py`

Rationale for third: Without reliable AEC, the device is turn-gated — users must wait for Jaapje to finish speaking before issuing a new command. This is the difference between a walkie-talkie and a natural conversation partner. Spike #21 already proved the XVF3800 works on Pi; this spike resolves the echo suppression quality required for production.

---

### 4. #11 Hardware Buttons and Rotary Encoder

**Priority**: Medium. Physical interaction controls.

Blocks: Tactile UX for pause/play, volume, hang-up.

Can run parallel to #22 (different hardware subsystem — GPIO vs USB audio DSP).

Acceptance criteria:

- Button presses (short/long) detected reliably
- Rotary encoder direction and speed detected without missing steps
- Debounce strategy validated
- Library choice documented (RPi.GPIO / gpiozero / libgpiod / pigpio)

---

### 5. #9 Radio Stream Buffering

**Priority**: Medium. Gate for Phase 1 (Radio + Chat).

Blocks: Radio pause/seek, consistent controls across all audio types.

Acceptance criteria:

- Live NPO stream captured and buffered to SSD while playing
- Pause, resume, and seek within buffered stream working
- Latency and SSD space consumption documented
- Library choice documented (python-vlc / ffmpeg-python / gstreamer)

Rationale: Radio is the first content type the user can use (PRD Phase 1). Buffering to SSD is the model for all content — validate the approach here before building books and newspapers on the same pattern.

---

### 6. #12 Agent Browser Domain JS Libraries

**Priority**: High (longest-lead item). Foundation for ALL content automation.

Blocks: Phase 2 (Books) and Phase 3 (Newspapers).

Start as soon as #3 clears — this is the highest-uncertainty technical spike and the foundation for two shipping phases.

Acceptance criteria:

- Prototype Python module for Passend Lezen: list audiobooks, download one
- Agent Browser crawl → generate → run pipeline validated end-to-end
- Authentication persistence confirmed
- Interface designed to be replicable for newspaper providers
- Subprocess invocation pattern from Python established

Rationale: If Agent Browser can't reliably automate Passend Lezen, the books feature needs a Plan B (direct API reverse-engineering, manual download workflow, or scope reduction). De-risking this early prevents building Phase 2 on a broken foundation. The crawl-generate-run pattern also applies to newspaper scraping — a single spike validates both content pipelines.

---

### 7. #4 Newspaper Scraping

**Priority**: Medium. Gate for Phase 3 (Newspapers).

Depends on: #12 (Agent Browser foundation).

Acceptance criteria:

- Login to NRC.nl and Trouw.nl via Agent Browser with session persistence
- Headline elements and article body elements identified with stable refs
- Anti-bot detection results documented (CAPTCHA, 429, Cloudflare)
- Ref stability across page loads tested

---

### 8. #5 Bluetooth HFP

**Priority**: Medium. Gate for Phase 4 (Phone).

Blocks: Phone call audio routing.

Independent track — can start any time Pi hardware is available. Not on the critical path for Phases 0-3.

Acceptance criteria:

- 24-hour HFP connection uptime documented
- Call audio quality assessed (bidirectional, echo, distortion)
- Reconnection behavior after phone reboot tested
- Signal strength (RSSI) through plywood enclosure measured

---

### 9. #6 USB Tethering

**Priority**: Low. Connectivity fallback resilience.

Blocks: Mobile data fallback reliability.

Timeboxed to 1 hour. Can be done any time phone hardware is available.

Acceptance criteria:

- USB tethering enabled headlessly on target Android phone
- Persistence across phone reboots tested (or auto-trigger on USB connection)
- Commands, phone model, Android version, quirks documented

---

### 10. #13 Responsive Admin Panel

**Priority**: Low. Cross-cutting infrastructure.

Does not block any shipping phase. Build incrementally alongside all other work.

Acceptance criteria:

- Minimal single-page admin panel showing live device state
- Responsive while Gemini Live session runs in parallel
- Architecture decision: same asyncio loop vs separate thread/process
- Real-time state streaming approach chosen (SSE / WebSocket / polling)

## Parallelization Opportunities

| Track                  | Spikes        | Timing                                           |
| ---------------------- | ------------- | ------------------------------------------------ |
| **Core**               | #7 → #3 → #22 | Must be sequential (each validates the previous) |
| **Hardware**           | #11           | Parallel with #22                                |
| **Content foundation** | #12 → #4      | Start #12 as soon as #3 clears; #4 follows       |
| **Phone**              | #5, #6        | Start any time Pi + phone hardware available     |
| **Radio**              | #9            | Start after #3 clears                            |
| **Admin**              | #13           | Incremental, any time                            |

## Next Action

Start **#7 Porcupine wake word detection**.
