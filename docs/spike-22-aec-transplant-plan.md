# Transplant plan: aec-jaapje's AEC/barge-in into jaapje

**Status**: planned, not yet implemented. Work happens on branch `transplant-aec-poc` (created off `spike-22-aec-plan` at `6f708b7`, not off `main` — see "Branch" below for why).

## Context

Spike #22 (`docs/spike-22-aec-plan.md`, branch `spike-22-aec-plan`) spent eight live, human-confirmed measurement rounds trying to make barge-in work: `FULL`/`BLANKED`/`TURN_GATED` rungs, Gemini VAD sensitivity tuning, XVF3800 DSP knobs (`PP_DTSENSITIVE`, `PP_ATTNS_MODE`, `PP_FMIN_SPEINDEX`), and a live streaming software-AEC second stage (speexdsp) at two filter lengths. Every attempt still produced confirmed false self-interrupts. The root cause the spike settled on (§0.11, backed by real recorded amplitude data): residual echo sits at the noise floor *by RMS energy* but stays structurally speech-shaped, so a single-frame amplitude threshold can't separate it from real speech — hardware AEC (`I2S_DAC_DSP_ENABLE=0`) works fine, but nothing in jaapje's mic-gating logic can reliably tell "echo tail" from "user talking" frame-by-frame. `TURN_GATED` (mic off whenever anything plays) ships today; real barge-in doesn't.

The sibling repo `/home/robert/aec-jaapje` independently built a materially different answer in about a week: **no software AEC at all** — hardware AEC only — plus a **duration/hysteresis gate** (`PlaybackSpeechGate`) that requires a *sustained* run of loud frames (280ms within a 600ms window) before releasing buffered pre-roll audio to Gemini's own server-side VAD, instead of gating on a single frame's amplitude. This is exactly the "duration-based gate" direction jaapje's own research flagged as untried and promising, now built and field-tested. The owner considers it production ready and wants it to replace jaapje's current AEC/barge-in code, with the source repo's code changed as little as possible and its audio-processing core untouched.

## Decisions locked in before this plan was finalized

- **google-genai version**: upgrade jaapje from `1.75.0`/`>=1.30.0` to match aec-jaapje's `>=2.13,<3` (locked `2.17.0`), rather than hand-adapting aec-jaapje's Gemini adapter code down to the older SDK. This lets the adapter/decoder/VAD-config logic carry over close to verbatim. Requires a compat check of jaapje's `tools.py` (function-calling declarations) against the 2.x SDK shape.
- **Scope**: this pass ports only the core AEC/barge-in dependency chain — `PlaybackSpeechGate` + resampler (in `audio.py`), `playback.py`, `capture.py`, `domain.py`, `xvf.py`, `metrics.py`. aec-jaapje's observability/lifecycle glue (`health.py`, `console.py`, `transcript.py`, `lifecycle.py`) is explicitly **deferred** to a later pass.
- **Branch**: a new branch (`transplant-aec-poc`), not a continuation of `spike-22-aec-plan` itself — the spike branch gets no further commits, stays exactly as it is. Originally attempted off `main`, but `main` and `spike-22-aec-plan` diverged at `ff19923` and none of the spike's work has been merged forward — `main` is missing `configs/xvf3800-aec.txt` (applies the `I2S_DAC_DSP_ENABLE=0` hardware fix), `scripts/aec_probe.py`/`scripts/99-xvf3800.rules` (the diagnostic tooling this plan's verification steps depend on), and the `docs/xvf3800-*.txt` ground-truth dumps. Recreated off `spike-22-aec-plan`'s tip instead, so those files are present and the plan's assumptions hold as written.

## Facts verified during planning (not assumptions)

- **`xvf_host` binary is already identical.** `sha256sum` of jaapje's `tools/xvf3800/xvf_host` and aec-jaapje's `tools/xvf3800/host_control/rpi_64bit/xvf_host` both give `63f89c6672c0d89bc82d8182cb36013ac3619288780f315a2e0373fb3ed771f2` — exactly aec-jaapje's pinned `PINNED_XVF_HOST_SHA256`/`PINNED_XVF_HOST_REVISION` (`xvf.py:21-24`). aec-jaapje's fail-closed hardware preflight will validate against jaapje's existing binary with **zero changes to the pin constants** — only the default *path* differs (jaapje: flat `tools/xvf3800/xvf_host`; aec-jaapje: nested `tools/xvf3800/host_control/rpi_64bit/xvf_host`).
- **The `I2S_DAC_DSP_ENABLE=0` hardware fix is already applied and saved to jaapje's device flash** (per `AGENTS.md`/`configs/xvf3800-aec.txt`, applied by `setup-pi.sh`) — the hardware side of this transplant is very likely already done; the gap to close is almost entirely software.
- **Python 3.14 is already available locally via `uv`** (`uv python list` shows `cpython-3.14.5-linux-aarch64-gnu` installed, the same interpreter aec-jaapje's `.venv` uses) — bumping jaapje's floor from `>=3.12` to `>=3.14,<3.15` to match aec-jaapje exactly is mechanical, not a new install/build risk.
- **Both repos already agree** on 16kHz capture/playback, 24kHz Gemini output, channel-1-is-ASR/channel-0-is-conference, and "match device by name substring, never ALSA index." aec-jaapje's `.gitignore` is a near-verbatim copy of jaapje's, confirming it was scaffolded from jaapje directly.

## Non-goals for this pass

- Wiring `wake_word.py` into the live loop (already unwired today; stays that way — unrelated to this transplant).
- Porting `health.py`, `console.py`, `transcript.py`, `lifecycle.py` from aec-jaapje.
- Building anything equivalent to aec-jaapje's `qualification-manifest.json`/release-gate scripts.
- Any change to files in `/home/robert/aec-jaapje` itself.

## Strategy

Treat aec-jaapje's DSP-critical modules as **transplanted essentially unmodified** — copied in with import-path renames only, no logic changes, so future upstream diffs stay trivial. Treat aec-jaapje's `app.py`/`config.py`/`gemini.py` as **design references, not verbatim ports** — jaapje's own `agent.py`/`__main__.py` gets rewritten to use the same mechanisms (gate wiring order, preflight-before-connect, typed event decoding) but keeps jaapje's existing CLI/Taskfile/personality/tool-calling conventions rather than adopting aec-jaapje's `make`/`argparse`-dataclass/flat-package conventions wholesale.

### Core modules — port near-verbatim (new files under `src/jaapje/`)

Each of these should start life as a literal copy from aec-jaapje, then get only import-line edits — nothing else.

| aec-jaapje source | new jaapje file | allowed changes |
|---|---|---|
| `aec_poc/domain.py` | `src/jaapje/domain.py` | import path only |
| `aec_poc/playback.py` | `src/jaapje/playback.py` | import path only |
| `aec_poc/capture.py` | `src/jaapje/capture.py` | import path only |
| `aec_poc/xvf.py` | `src/jaapje/xvf.py` | import path only, plus the default `xvf_host` path constant (jaapje's binary lives at a different relative path — see below) |
| `aec_poc/metrics.py` | `src/jaapje/metrics.py` | import path only |
| `aec_poc/audio.py`'s `PlaybackSpeechGate`, `StreamingLinearResampler`, `extract_asr_channel`, `mono_pcm16_to_stereo`, `pcm16_rms_dbfs` | merged into `src/jaapje/audio.py` | import path only, identical names |

### Files removed from jaapje

- `src/jaapje/barge_in.py` (`BargeInPolicy`/`BargeInRung`) — superseded by `PlaybackSpeechGate`.
- The *live-wired* half of `src/jaapje/aec.py`: `EchoCanceller` Protocol, `apply_software_aec`, `StreamingEchoCanceller` — superseded by hardware-AEC-only + `PlaybackSpeechGate`. **Keep** the diagnostic-only half (`rms_dbfs`, `OutputCheck`/`EchoVerdict`, `classify_echo_floor`, `EchoFloorReport`, `measure_echo_floor`, `frame_levels_dbfs`, `percentile`, `GateThresholdReport`/`evaluate_gate_threshold`) — `scripts/aec_probe.py` and its tests still use these, and they're out of scope for this pass.
- `vendor/speexdsp-python/` and the `speexdsp` dependency + `[tool.uv.sources]` entry in `pyproject.toml`.
- `tests/test_barge_in.py` — replaced by ported `PlaybackSpeechGate` tests.
- The `StreamingEchoCanceller`/`apply_software_aec` test classes in `tests/test_aec.py` (keep the rest).

### Files significantly rewritten (jaapje-specific, referencing aec-jaapje as a pattern, not copying its file)

- **`src/jaapje/audio.py`'s `AudioHAL`** — internals re-plumbed onto `playback.py`'s `InterruptiblePCMBuffer`/`PlaybackActivity` and `capture.py`'s `CaptureBridge`, replacing the current ad hoc bytearray buffer + per-chunk `asyncio.run_coroutine_threadsafe`. `_start_full_duplex` wires `PlaybackSpeechGate` ahead of `self._input_callback` instead of `BargeInPolicy.should_forward_mic_audio`. Keep `find_device_index` and `apply_gain` (aec-jaapje has no gain control; this is jaapje's own useful addition — keep it). `select_pcm_channel`/`mono_to_stereo` are superseded by the ported `extract_asr_channel`/`mono_pcm16_to_stereo`.
- **`src/jaapje/agent.py`** — Gemini event handling rewritten against `google-genai` 2.x. Add a small new `src/jaapje/gemini_events.py`, *adapted* (not copied) from `aec_poc/gemini.py`'s `GeminiEventDecoder` pattern — trimmed to what jaapje actually needs (model audio, transcripts, turn-complete, interrupted, tool-calls, go-away) and re-verified field-by-field against the 2.x SDK, replacing the current ad hoc `response.server_content` branching. `VadConfig` gains `end_of_speech_sensitivity`/`silence_duration_ms` (aec-jaapje found these worth setting explicitly). Tool-call dispatch (`_handle_tool_calls`) stays as-is, wired through the new decoder's typed events instead of raw SDK objects.
- **`src/jaapje/__main__.py`** — replace `--barge-in-rung`/`--blanking-window-ms`/`--software-aec`/`--software-aec-filter-length` with `--gate-threshold-dbfs` (default `-26.0`), `--gate-window-ms` (`600`), `--gate-min-active-ms` (`280`), `--gate-preroll-ms` (`800`), `--no-barge-in-gate`, and `--xvf-host-path`/`XVF_HOST_PATH` env override (default: jaapje's existing `tools/xvf3800/xvf_host`). Keep `--vad-start-sensitivity`; add `--silence-ms`. Wire `xvf.py`'s `XVFHostAdapter` as a startup preflight — a capability jaapje doesn't have today — before constructing `AudioHAL`/`JaapjeAgent`, failing closed with a clear remediation message on mismatch.

### `pyproject.toml` changes

- `requires-python`: `>=3.12` → `>=3.14,<3.15`
- `google-genai`: `>=1.30.0` → `>=2.13,<3`
- remove `speexdsp` dependency and its `[tool.uv.sources]` entry
- `ruff` `target-version`: `py312` → `py314`
- leave `livekit-wakeword`, `httpx`, `pyaudio`, `python-dotenv`, `curl-cffi`, `selectolax` unchanged

### Tests — port with calibration data preserved byte-for-byte

Translate aec-jaapje's `unittest` tests to jaapje's `pytest` style, but do not touch the recorded numbers:

- `tests/test_playback_gate.py` ← `PlaybackSpeechGateTests`, including the exact recorded dBFS sequences (the `-28.2, -22.5, -17.9, ...` false-burst sequence and the `-20.5, -13.7, -23.4, ...` real-barge-in sequence) and their exact `confirmation_latency_ms` expectations (e.g. `440.0`). This is real acoustic calibration data — don't "clean it up."
- `tests/test_playback.py` ← `InterruptiblePCMBuffer`/`PlaybackActivity` tests.
- `tests/test_capture.py` ← `CaptureBridge` tests (drop-oldest policy, single-outstanding-wakeup).
- `tests/test_domain.py` ← value-type validation tests.
- `tests/test_xvf.py` ← `XVFHostAdapter` preflight tests, same mocked `CommandRunner`-fake pattern (no real hardware needed) — pin constants carry over unchanged, since jaapje's binary hash already matches.
- Keep `tests/test_aec.py`'s diagnostic-only classes; drop the `StreamingEchoCanceller`-related ones.

### Sequencing — small, individually-verifiable commits

Each step should pass `task check` before the next begins, mirroring aec-jaapje's own phased commit discipline:

1. **Pure addition, nothing wired in yet.** Add `domain.py`, `playback.py`, `capture.py`, `metrics.py`, `xvf.py` verbatim plus their ported tests. Zero behavior change to the running app.
2. **SDK/interpreter bump.** `google-genai` → 2.x, Python floor → 3.14. Fix whatever `tools.py`/`agent.py` breaks against the new SDK shape as an isolated compat pass; run `task check`.
3. **Behavior-preserving buffer swap.** Re-plumb `AudioHAL` onto `playback.py`/`capture.py` internally. Still `TURN_GATED`, no gate change yet — `task test-audio` and the existing smoke test must still pass unchanged.
4. **The actual barge-in swap.** Add `PlaybackSpeechGate`/`StreamingLinearResampler` to `audio.py`, wire into `_start_full_duplex`, add the new gate CLI flags, remove `BargeInPolicy`/`StreamingEchoCanceller`/`--software-aec*` flags/`barge_in.py`/trim `aec.py`/drop the `speexdsp` vendor+dependency.
5. **Hardware preflight.** Wire `xvf.py`'s fail-closed preflight into `__main__.py` before agent startup.
6. **Docs pass.** Rewrite `AGENTS.md`'s architecture section for the new reality (hardware-AEC-primary + `PlaybackSpeechGate`, no software AEC), add a short note in `docs/spike-22-aec-plan.md` recording that the spike's question was resolved by this transplant (cross-referencing this doc), update `docs/xvf3800-notes.md` if the `xvf_host` path default changed.

### Verification plan

- `task check` (lint + typecheck + test + test-audio) after every commit above.
- The XVF3800 preflight itself is the acceptance test for step 5 — since the SHA-256/revision pins already match jaapje's real binary (verified above), `task start` should print a clean preflight pass on first wiring; a failure there means something about jaapje's actual on-device DSP settings has drifted from `configs/xvf3800-aec.txt`, which is itself worth knowing.
- Before any live conversational test: reuse aec-jaapje's `--self-echo-test` design intent — deterministic, silent-room, no human needed — as a first acoustic check. Porting that exact flag is out of scope for this pass, so in the meantime use `scripts/aec_probe.py`'s existing `echo-floor` subcommand for the same kind of check.
- **Live barge-in re-test, with the standing alert-first rule**: chime and wait for explicit confirmation before starting any live-audio session. Once confirmed, manually re-attempt the scenario from `spike-22-aec-plan.md` §0.1 (speak during playback, expect exactly one genuine interrupt and zero false ones).
- **Gate calibration is tied to aec-jaapje's specific 20cm/100%-volume physical setup** — treat jaapje's own typical operating distance/volume as unverified until tested live. If jaapje's real usage pattern differs enough that the `-26dBFS`/600ms/280ms/800ms defaults misbehave, `aec_probe.py`'s existing `gate-profile`/`gate-compare` subcommands are the right tool to re-derive jaapje-specific thresholds — do not hand-tune blind.
- Full regression pass against all eight previously-failed C1 scenarios logged in `spike-22-aec-plan.md` §0.1–§0.10, confirming each now passes (or documenting precisely which doesn't, if local re-tuning turns out to be needed).

### Residual risks worth naming explicitly

- The `google-genai` 1.x→2.x bump is the single biggest unknown outside the audio path itself — it can change more than `tools.py`'s `FunctionDeclaration` shape (e.g. `LiveConnectConfig`/`realtime_input_config` field shapes, `StartSensitivity`/`EndSensitivity` enum locations). Step 2 above isolates this from the audio changes specifically so it can be debugged independently.
- `PlaybackSpeechGate`'s calibration constants are real measured numbers from one specific room/speaker/distance — carrying them over is the right starting point, not a guarantee they're correct for jaapje's physical setup without a live check.
- `app.py`'s own authors flag it as a "Divergent Change" risk file precisely because it mixes many unrelated concerns — this plan deliberately does not port it wholesale for that reason, but that means jaapje's rewritten `agent.py`/`__main__.py` needs its own careful review rather than inheriting aec-jaapje's already-hardened wiring outright.
