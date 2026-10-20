# Jaapje

Agent-operating notes for this repo. For the project description, status, and human-oriented setup instructions, see [README.md](README.md).

Jaapje: a voice-first AI assistant device for a visually impaired user, running on a Raspberry Pi 4. Single-process Python that streams mic audio to the Gemini Live API and plays back the response, with tool-calling for news/time/weather. The full product spec is the PRD in GitHub issue #1; this repo currently implements only a small early slice of it (see README.md's "Status" section for what's built vs. not).

## Tech Stack

Python 3.14 with the Google GenAI SDK (`google-genai` 2.x), targeting the Gemini Live API. The production runtime is single-process Python — no TypeScript or Bun, no separate services — though vendored examples may contain other languages. `uv` manages dependencies, `ruff`/`pyright` (strict) handle lint/types, `Taskfile.yml` is the command runner. The software is intended to run on a Raspberry Pi 4 with Tailscale as the security protection.

## Commands

```bash
task setup                                    # uv sync --dev
task start                                    # run the agent (task start -- --input-device XVF3800)
task lint                                     # ruff check
task fmt                                      # ruff check --fix && ruff format
task typecheck                                # pyright, strict: src/jaapje + providers/nrc/module
task test                                     # hermetic pytest suite
task check                                    # lint + typecheck + pytest + test-audio — run before committing
task test-audio                               # AudioHAL smoke test: list devices, record 3s, play a tone
task aec-probe                                # XVF3800 echo-floor measurement (needs the hardware)
task test-wake-word                           # wake word accuracy/latency benchmark (stub detector by default)
task record-wake-word -- --label jaapje --speaker <name>
task record-noise -- --category tv
task lock                                     # uv lock
```

Most `src/jaapje/test_*.py` files are argparse-driven harness scripts. The repository also has a hermetic pytest suite, including NRC binding tests; run it with `task test` or `uv run pytest -q`. `uv run python -m jaapje.test_wake_word_cached` (parity + latency checks for the cached detector) isn't wrapped in the Taskfile; run it directly.

The voice agent requires `.env` with `GEMINI_API_KEY` (copy from `.env.example`). The standalone NRC CLI optionally reads exported `NRC_USERNAME` and `NRC_PASSWORD`; it does not need them for voice-agent use. Never commit credentials or browser-authentication state.

## Before finishing a task

Run `task check` (lint + typecheck + pytest + audio smoke test). For wake-word changes, also run the relevant harness directly (`uv run python -m jaapje.test_wake_word_cached` or `task test-wake-word`) — these aren't wired into `task check`.

## Architecture

**The voice runtime is a single process with four composable pieces**, wired together in `__main__.py`:

- `audio.py` — `AudioHAL`: PyAudio wrapper. Owns all mic/speaker I/O, built on top of `domain.py`/`playback.py`/`capture.py`'s value types and buffers (see "Audio pipeline" below).
- `wake_word.py` — `WakeWordDetector` implementations. **Not yet wired into the run loop** — the agent currently connects straight to Gemini Live on startup instead of gating on wake word detection. Treat this file as a standalone, tested-in-isolation component when working on it.
- `tools.py` — `ToolRegistry`: name→handler map, separate from the Gemini `FunctionDeclaration` list returned by `declarations()`. These two are *not* auto-derived from each other — adding a tool means updating both `create_registry()` and `declarations()`.
- `agent.py` — `JaapjeAgent` + free functions. Orchestrates the other three plus the Gemini Live session, decoding responses via `gemini_events.py`'s typed events rather than branching on raw SDK objects.

**Provider bindings** are separate packages for externally authenticated services. The shipped NRC binding lives in `providers/nrc/`, with recon notes, an operational model, a CLI, and pytest contract tests. It is not yet registered in `ToolRegistry` or invoked by the voice agent.

**Audio/AEC modules** (spike #22 transplant, 2026-08-13 — see [spike-22-aec-transplant-plan.md](docs/spike-22-aec-transplant-plan.md)): `domain.py` (validated PCM value types), `playback.py` (`InterruptiblePCMBuffer`/`PlaybackActivity`), `capture.py` (`CaptureBridge`, a bounded thread-to-asyncio handoff), `config.py` (`GateConfig`/`HardwareConfig`), `metrics.py` (`analyze_echo`, used by `scripts/aec_probe.py`), and `xvf.py` (`XVFHostAdapter`, the read-only fail-closed hardware preflight) are ported near-verbatim from the sibling repo `aec-jaapje`, which independently arrived at hardware-AEC-only + a duration-gated barge-in policy and field-tested it. Treat these as upstream modules — import-path-only changes, so future diffs against `aec-jaapje` stay trivial.

**Audio pipeline** (`audio.py`):

- Mic capture: PyAudio C-thread callback (`AudioHAL._start_full_duplex`) reserves a sequence/timestamp via `CaptureBridge.reserve()`, extracts the XVF3800's ASR channel (`extract_asr_channel`, channel 1 — channel 0 is "conference"), and publishes unconditionally via `CaptureBridge.publish()`, tagged with `PlaybackActivity.is_active()` (true for 250ms after the most recent physically emitted playback sample). No forward/suppress decision is made in the callback — see "Barge-in" below. `agent.py`'s `_audio_sender` pulls chunks via `AudioHAL.receive_capture()` (async, one `call_soon_threadsafe` wakeup per pending epoch rather than one coroutine submission per mic chunk) and sends them to Gemini.
- Playback: Gemini `inline_data` (24kHz) → `_play_inline()` in `agent.py` → `apply_gain()` → `hal.enqueue_audio(pcm, sample_rate)`, which resamples via a persistent `StreamingLinearResampler` (phase-continuous across chunks, unlike a stateless per-chunk decimator) and appends to an `InterruptiblePCMBuffer` drained by a PyAudio output-stream callback, padding with silence rather than blocking.
- `AudioConfig` sample rates matter: mic input and hardware playback are both 16kHz; Gemini's native output is 24kHz, hence the resample step on every response chunk.
- When input and output device indices are equal, `AudioHAL` switches to a single full-duplex stream (`_start_full_duplex`) instead of two streams, converting the rendered mono chunk to stereo via `mono_pcm16_to_stereo` (left channel doubles as the hardware AEC reference).
- Capture callbacks are 640 samples (40 ms) at 16kHz, because `_audio_sender` passes each one directly to `PlaybackSpeechGate` as one calibrated 40 ms frame; gate-enabled capture refuses incompatible buffer sizes. When the gate opens, `_audio_sender` clears playback locally before sending pre-roll, and `_receive_loop` discards further audio from that model turn until `Interrupted`/`TurnComplete` (`JaapjeAgent.model_turn_open`/`discard_model_audio`, reset on capture start). See #36 in [runtime operations](docs/issue-34-runtime-operations.md#issue-36-capturegate-duration-correction).

**Hardware AEC works on the device** (spike #22, measured 2026-08-05): residual echo measures at the room noise floor once `I2S_DAC_DSP_ENABLE` is `0`. The fix lives in `configs/xvf3800-aec.txt`, applied and saved to the chip's flash by `setup-pi.sh`. **Barge-in is software-AEC-free** as of the spike #22 transplant: eight live C1 measurements (2026-08-05, see [spike-22-aec-plan.md §0.1-§0.10](docs/spike-22-aec-plan.md)) found every rung/VAD-tuning/firmware-knob/streaming-software-AEC combination tried still produced false self-interrupts, because residual echo sits at the noise floor by RMS energy but stays structurally speech-shaped — no amplitude threshold, blanking window, or single-frame heuristic can separate it from real speech. The sibling repo `aec-jaapje` (`/home/robert/aec-jaapje`) independently built and field-tested the untried, promising alternative the spike's own research had flagged: **no software AEC at all**, plus a **duration/hysteresis gate**. `audio.py`'s `PlaybackSpeechGate` (config: `config.py`'s `GateConfig`, defaults `-26.0` dBFS / 600ms window / 280ms min-active / 800ms preroll) requires a *sustained* run of loud 40ms frames within a sliding window before releasing buffered pre-roll audio, instead of gating on a single frame's amplitude. It's applied downstream of capture, in `agent.py`'s `_audio_sender` — not inside the PyAudio callback — since it needs a window of frames to decide, not one callback's worth; `JaapjeAgent.gate` is `None` when `--no-barge-in-gate` is passed, forwarding every frame unfiltered. `src/jaapje/aec.py` + `scripts/aec_probe.py` are now purely the hardware-diagnostic harness (offline, batch-only, `rms_dbfs`/`classify_echo_floor`/`measure_echo_floor`/`evaluate_gate_threshold` etc.) — the live-wired software-AEC path (`StreamingEchoCanceller`, `apply_software_aec`, the `speexdsp` dependency, `barge_in.py`'s `BargeInPolicy`) is gone entirely. **`PlaybackSpeechGate`'s calibration constants are aec-jaapje's own measured numbers from one specific room/speaker/20cm/100%-volume setup** — carried over as the right starting point, not a guarantee they're correct for jaapje's physical setup. A first live C1 re-test on jaapje's actual hardware (2026-08-14, see [spike-22-aec-plan.md §0.14](docs/spike-22-aec-plan.md)) passed cleanly with these constants untouched — 0 confirmed false self-interrupts, 4 confirmed genuine, in a ~3.5 minute session — but on a small sample next to spike #22's earlier 11-24-interrupt rounds, so treat as promising, not durably closed; re-derive with `aec_probe.py`'s `gate-profile`/`gate-compare` subcommands if a longer session surfaces false interrupts, rather than hand-tuning blind.

**XVF3800 hardware preflight** (`xvf.py`, wired into `__main__.py` before any audio streams or Gemini sessions start): `XVFHostAdapter.validate_static()` checks the `xvf_host` binary's SHA-256/revision against a pinned value, firmware `2.0.9`, and every `I2S_DAC_DSP_ENABLE`/`SHF_BYPASS`/`PP_ECHOONOFF`/`AEC_ASROUTONOFF`/`AUDIO_MGR_OP_R` setting the AEC depends on, failing closed with a remediation command on any mismatch and never attempting a configuration write itself. `--xvf-host-path`/`XVF_HOST_PATH` override the binary path (default: jaapje's `tools/xvf3800/xvf_host`).

**Live AEC convergence (#37)** is separate from static preflight. `__main__._run_monitored_session()` owns one monitor across Gemini reconnects; `AudioHAL.set_model_audio_observer()` feeds model bytes rendered by either playback callback, in the mono hardware format before stereo duplication. For convergence policy, health interpretation, failure cleanup, or live acceptance, read [runtime convergence operations](docs/issue-34-runtime-operations.md#issue-37-live-aec-convergence).

**Gemini session lifecycle** (`agent.py`):

- `JaapjeAgent.run_session()` is an outer reconnect loop (2s backoff on error) around `client.aio.live.connect()`. Each connection awaits `JaapjeAgent.system_instruction` (a `SystemInstructionProvider`, #42) before connecting, so reconnects get fresh context; a provider failure is a retried connection failure, never a permanent setup rejection.
- Each connection supervises sender and receiver together; normal receive completion/GoAway reconnects after cleanup. Capture-start, opening-cue, sender, or unsafe-cleanup failure exits instead of reusing suspect audio state; fatal paths request shutdown only after cleanup. `_receive_loop()` still re-enters `session.receive()` after each response burst.
- **Listening cues** (#39, `cues.py` + `AudioHAL.play_opening_cue()`/`play_closing_cue()`): every connection plays a rising two-note cue after capture starts and before the sender/receiver start, and — once it reached listening — a falling cue in cleanup after the playback drain and before capture stops (covers reconnect and SIGINT/SIGTERM). Cue-era and startup capture are discarded at the opening handoff, and a 250 ms playback tail keeps the gate engaged. Cues bypass the model ring, so they never count as model audio, underrun, or convergence warm-up. Session-path tests must drive the simulated device clock (`test_agent.render_cues`, or `RuntimeRig`'s default clock) or each connection blocks until the cue timeout. For timing limits and health fields, read [listening cues](docs/issue-34-runtime-operations.md#issue-39-listening-cues).
- `_receive_loop` dispatches `gemini_events.decode()`'s typed events; it also records transcript deltas/terminal states and ignores completion in an interrupted message. Unknown-payload diagnostics and session resumption remain omitted.
- Tool handlers are `handler(args, context)`: `args` is Gemini's JSON, `context` a trusted `tools.CallContext` built by Python (originating input UTC time, run/session/turn IDs from `ConversationTranscript.tool_call_origin()`, Gemini call ID, `actor="agent"`). The model cannot set context fields; same-named args stay in `args`. Handlers may be sync or async (`_handle_tool_calls` dispatches via `inspect.iscoroutinefunction`, running sync handlers in an executor so they don't block the event loop).
- Free functions (`_receive_messages`, `_receive_loop`, `_handle_tool_calls`, `_play_inline`) are deliberately kept outside the `JaapjeAgent` class so they're testable without a full class instance — this split is an intentional convention, not incidental structure.
- `request_shutdown()` signals stop without doing I/O; `await shutdown()` owns idempotent final audio cleanup. `__main__.py` owns SIGINT/SIGTERM, final sink closing, and supervision exit status. Per-session cleanup closes both SDK client handles and never waits on console/transcript output.

**Health / transcript / lifecycle work (#34, #49)**: `health.py`, `transcript.py`, `console.py`, and `lifecycle.py` are independently implemented, inspired by prototype contracts rather than copied source. Persistent text is opt-in: `--transcript-dir` (30 days/100 MiB) or the SSD diagnostic profile `--diagnostic-log-dir` + `--diagnostic-mount` (12 months/5 GB, mount-validated with no SD fallback, the only learning input via `TranscriptConfig.learning`). One writer/ledger serves both; schema 2 adds `kind`, `tool_call`/`tool_result` (`actor: agent`, `caused_by_turn_id`), and `read_transcripts()` reads v1 and v2. It is not memory and never proves physical playback. For storage/privacy changes, sink failures, cleanup deadlines, or live acceptance, read [runtime operations and verification](docs/issue-34-runtime-operations.md). Audible barge-in overlap remains #36; do not infer acceptance from interruption logs.

**Wake word** (`wake_word.py`, `wakeword-training/`, `configs/`): a custom-trained Dutch ONNX model ("Jaapje") via LiveKit WakeWord — see `docs/spike-7-findings.md` for the underlying evaluation. Three detector implementations share one interface:

- `StubDetector` — deterministic, fires every N frames, used by the harness/CI-style tests.
- `LiveKitWakeWordDetector` — runs the full `livekit-wakeword` ONNX pipeline (mel → embeddings → classifier) every stride over a sliding 2s window.
- `CachedLiveKitWakeWordDetector` — the production-intended variant. Caches the 15 of 16 embedding windows that don't change between strides, computing only the newest one (~12x speedup on Pi 4, ~278ms → ~22ms per prediction). This *requires* the pinned mel front-end (`wakeword-training/melspectrogram.pinned.onnx`, generated by `scripts/patch_mel_pinned.py`) because the stock mel model's global `ReduceMax` normalization breaks the shift-invariance the caching relies on — passing the unpinned mel here silently produces wrong scores on real speech.

**Tools** (`tools.py`): `get_news` fetches public RSS feeds directly (NOS/NRC/Trouw) — this is a simplified stand-in, not the PRD's authenticated Agent-Browser scraping + TTS caching pipeline. `get_weather` is currently a stub (always replies unavailable). `get_time` is fully implemented.

**Personality**: Dutch system prompt loaded from `personality.txt` at the repo root at startup (`__main__.py`); `PERSONALITY_PATH` overrides it. Each connection's instruction is that text plus the memory section from `MemoryWorker.instruction_provider()`. `JaapjeAgent` has a hardcoded Dutch default (`agent.py`'s `PERSONALITY_PROMPT`) when constructed directly, but normal startup requires a readable personality file.

**Memory** (`src/jaapje/memory/`, spec #31; preferences slice built in #43, discovery/`readMemory` in #44, other domains follow in #45–#57). Import only from the package (`jaapje.memory`); `_*.py` modules are private:

- **Root** — `--memory-root` / `JAAPJE_MEMORY_ROOT`, default the repo's gitignored `memory/`. Startup (`MemoryWorker.initialize()`) creates `people/ books/ preferences/ notes/ habits/`, empty fixed-topic files (heading only) and the starter `person-attributes.md`; it never creates records or overwrites files, and reuses whichever pin variant (`_x.md`/`x.md`) exists — both present is a `conflict`, never merged. Tests must use `tmp_path` (`tests/conftest.py` points `JAAPJE_MEMORY_ROOT` at a temp dir).
- **Interface** — `MemoryStore` (sync: `initialize(now)`, `session_context(now)`, `read(indexed_path)`, `apply(command, provenance.CallContext)`) runs only on `MemoryWorker`'s single daemon thread (injectable `clock`, serialized writers, bounded queue, 3 s timeout). A timed-out write that already started returns `outcome_uncertain` and bars further mutations until it settles; a queued one is withdrawn as `unavailable`. Reads take no writer lock and are never barred. Commands are a closed union (`MemoryCommand`, today `SetPreference`), never `(path, text)`. Tools return `MemoryResult.to_json()` (`status`, Dutch `message`, `record`, `revision`, `data`, `choices`) under `FunctionResponse.response["result"]`.
- **Discovery and `readMemory`** — `_index.py` scans only the namespaces in `_store.NAMESPACES` (one level deep, filenames only, no body reads, rescanned on every read/write/assembly; no cache). Records are regular `*.md` files with UTF-8 names; dotfiles/temps, `.bak`/`~` backups, subdirectories, unknown directories and root files are not. Symlinked records, non-UTF-8 names and symlinked domain directories are refused and flagged (`unsafe_entry:`/`unsafe_directory:` conflicts). `_index.lookup(root_fd, namespaces, path)` is the only safe read path: it returns raw `Found(entry, namespace, data)` (+ `revision`) or `Refused`/`Stale(listing)`/`Unreadable(category)`, with no rendering. `MemoryStore.read` (`readMemory`) renders `Found` as the namespace's `usable` body plus `guidance`; unsafe/out-of-namespace paths are `invalid_input` without I/O, a stale path is `not_found` with the refreshed domain index in `message`/`choices`, a failed read is `unavailable` worded as a lookup failure. An unfiltered administrator view belongs on `lookup` too, never a second path check.
- **Session context** (`_context.py`; index lines come from `_index.DomainIndex.lines()`, shared with stale-path results) — rules + live recall/anti-fabrication policy + precedence, personality, filename index (`vastgezet`/`op aanvraag`; an empty domain says e.g. "geen notities"), registry names, notices, then bodies of pinned (`_`) records only. Unpinned `preferences/defaults.md` seeds only its path and a read-before-first-response instruction; reading it returns the personality style via the namespace's `guidance` hook. Which record is relevant and whether to call `readMemory` stay model decisions: verify live, never claim enforcement.
- **Adding a domain** — a `_<domain>.py` module with its command dataclass, `validate_*` (no I/O) and `write_*(root_fd, request)` (opens its own directory via `_storage.directory`, publishes via `_storage.publish`), one `case` in `MemoryStore.apply` running the write under `_locked`, its `_index.Namespace` replacing the generic entry in `_store.NAMESPACES` (which filenames are records, the filename-parsed index `label`, the `usable` body filter, read `guidance`), and its prompt section in `_context.py` (all prompt text, including the unavailable fallback, lives there).
- **Writes** — `_storage.write_atomic` (private same-dir temp, fsync, replace, dir fsync; failure after replace → `outcome_uncertain`), `_storage.publish` (revalidates directory identity and record bytes under the lock; a change → `conflict`), symlink-refusing dir-fd access, and the advisory `memory/.lock` (`flock`) held while publishing; a holder makes writes `unavailable`. Edits splice only an owned `- key: value` span; `!!!`/`xxx` fields are `protected`; duplicate/malformed owned keys are `conflict`.
- **Preferences** — `_preferences.py`: typed catalog (`personality` kort|gezellig, `default_newspaper` Trouw|NRC, `newspaper_speed`/`book_speed` as factors, `80%` → `0.8`), snapshot and writer; unknown keys are `invalid_input`. All preference topics start pinned. PRD defaults (gezellig, Trouw) are fallbacks stated in the prompt, never written. A personality change applies via the tool result now and the rebuilt instruction on reconnect; speed is stored without playback support.
- **Habits** — `_habits.py`: six fixed topics (`kranten boeken radio telefoon dagritme bediening`; `_dagritme.md`/`_bediening.md` start pinned). `parse_topic` returns one `HabitLine` per physical line with absolute spans (`prefix` marker/prose offsets, `text_end`, habit comment span), readable evidence `_(Nx, laatst YYYY-MM-DD)_` (`suffix` None → count 1/date unknown), replay metadata `<!-- habit:id=…; key=…; dates=…; state=active|pending|superseded -->` (`metadata` None when malformed or not at line end; prose kept) and the comment's `state`, read even from a malformed comment; it is the input for the nightly merge and admin marker edits. Context/`readMemory` (`Namespace.usable`) show only `live` lines — `xxx` never, `!!!` always, otherwise a line with a habit comment only when `state=active` — with the comment removed; the file is never rewritten. Markers cover one physical line. No live tool writes habits (`recordHabit` is not a Gemini tool).
- **Health** — `agent.health_snapshot()["memory"]`: state, per-channel `failures` (initialize/write/read = session assembly/lookup = `readMemory`, each cleared only by that channel's success), the union of startup and per-connection conflicts, and counts; never paths or contents.

Vocabulary, so terms stay consistent as later tickets land:

- **Memory layout** — per-domain directories under the memory root (one person/book/note per file, topic files for preferences/habits) plus `person-attributes.md` and `newspapers.md`. A leading `_` pins a file's body into every session. Dutch content, English `snake_case` keys. See ADR-0001 for why this rather than an agent-memory framework.
- **Preferences vs. habits** — *preferences* are what the user explicitly asked for (written immediately by `setPreference`/`setPersonality`); *habits* are patterns observed in behavior (written only by the nightly job). Preferences override habits, structurally: different files, different writers.
- **Habit analysis job** — nightly background Gemini text call, split into **extraction** (LLM, governed by an editable *mission prompt*) and **merge** (pure function, no network). The split is architectural: it makes the merge testable offline and makes extraction failure a safe no-op.
- **Authoritative / rejected markers** — `!!!` marks a line the administrator wrote or edited (the job never touches it); `xxx` marks a rejected line (never re-derived). Both sit at line start after any whitespace and any markdown structural token.
- **Diagnostic log** — rich JSONL on the SSD (not the SD card — write endurance), including ASR transcripts, response text, tool calls, and an `actor: user | agent` tag. Deliberately not privacy-minimized; see ADR-0002.

## Conventions

- Ruff applies across the repository (with vendored/reference exclusions); strict pyright covers `src/jaapje` and `providers/nrc/module`.
- `pyproject.toml` has no `train`/`eval`/`export`/`voxcpm` extras despite `configs/jaapje-wakeword.yaml` referencing `uv sync --extra train` — wake word *model training* (via `livekit-wakeword` CLI + VoxCPM2 Dutch TTS) is a separate, currently under-specified offline workflow from the app's own dependencies.

## Agent skills

### Agent browser

The Agent Browser skill has been installed. Use this skill for all browser interactions.

### Issue tracker

Issues live as GitHub issues. The PRD, spikes, user stories, tasks, and bugs all live as issues on the GitHub issue board. Use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`), no overrides — they already exist verbatim on the GitHub repo. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context; the domain glossary lives in this file's Architecture section above (no separate `CONTEXT.md`). Architectural decision records live in `docs/adr/`. See `docs/agents/domain.md`.

### PRD

The PRD lives in Github issue #1.
