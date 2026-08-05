# Jaapje

Agent-operating notes for this repo. For the project description, status, and human-oriented setup instructions, see [README.md](README.md).

Jaapje: a voice-first AI assistant device for a visually impaired user, running on a Raspberry Pi 4. Single-process Python that streams mic audio to the Gemini Live API and plays back the response, with tool-calling for news/time/weather. The full product spec is the PRD in GitHub issue #1; this repo currently implements only a small early slice of it (see README.md's "Status" section for what's built vs. not).

## Tech Stack

Python 3.12+ with the Google GenAI SDK (`google-genai`), targeting the Gemini Live API. The production runtime is single-process Python — no TypeScript or Bun, no separate services — though vendored examples may contain other languages. `uv` manages dependencies, `ruff`/`pyright` (strict) handle lint/types, `Taskfile.yml` is the command runner. The software is intended to run on a Raspberry Pi 4 with Tailscale as the security protection.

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

- `audio.py` — `AudioHAL`: PyAudio wrapper. Owns all mic/speaker I/O.
- `wake_word.py` — `WakeWordDetector` implementations. **Not yet wired into the run loop** — the agent currently connects straight to Gemini Live on startup instead of gating on wake word detection. Treat this file as a standalone, tested-in-isolation component when working on it.
- `tools.py` — `ToolRegistry`: name→handler map, separate from the Gemini `FunctionDeclaration` list returned by `declarations()`. These two are *not* auto-derived from each other — adding a tool means updating both `create_registry()` and `declarations()`.
- `agent.py` — `JaapjeAgent` + free functions. Orchestrates the other three plus the Gemini Live session.

**Provider bindings** are separate packages for externally authenticated services. The shipped NRC binding lives in `providers/nrc/`, with recon notes, an operational model, a CLI, and pytest contract tests. It is not yet registered in `ToolRegistry` or invoked by the voice agent.

**Audio pipeline** (`audio.py`):

- Mic capture: PyAudio C-thread callback → thread-safe push into an `asyncio.Queue` (bridged via `asyncio.run_coroutine_threadsafe`) → `_audio_sender` task in `agent.py` → `session.send_realtime_input()`.
- Playback: Gemini `inline_data` (24kHz) → `_play_inline()` in `agent.py` → `downsample_24k_to_16k()` → `apply_gain()` → `hal.enqueue_audio()` → a byte buffer drained by a PyAudio output-stream callback (`_ensure_output_stream`), padding with silence rather than blocking.
- `AudioConfig` sample rates matter: mic input and hardware playback are both 16kHz; Gemini's native output is 24kHz, hence the downsample step on every response chunk.
- When input and output device indices are equal, `AudioHAL` switches to a single full-duplex stream (`_start_full_duplex`) instead of two streams. That path also demultiplexes the XVF3800's 2-channel USB input, taking channel 1 (the ASR channel, channel 0 is "conference"), and gates mic capture off while `is_playing()` or `_model_speaking` is true — a software echo-avoidance heuristic, not true AEC.

**Hardware AEC now works on the device** (spike #22, 2026-08-05): residual echo measures at the room noise floor once `I2S_DAC_DSP_ENABLE` is `0`. The fix lives in `configs/xvf3800-aec.txt`, applied and saved to the chip's flash by `setup-pi.sh`. The software gate above is now expressed as `barge_in.py`'s `BargeInPolicy` (spike #22 Phase E), wired into `AudioHAL._start_full_duplex` and the `turn_complete` handler in `agent.py`. `AudioHAL` defaults to the `TURN_GATED` rung — today's exact behaviour — unless a caller opts into `FULL` or `BLANKED` via `--barge-in-rung`. **Barge-in is not shippable**: eight live C1 measurements (2026-08-05, see [spike-22-aec-plan.md §0.1-§0.3, §0.5, §0.7, §0.8, §0.9, §0.10](docs/spike-22-aec-plan.md)) — `FULL`, `BLANKED` at a generous 1500ms, `FULL` with Gemini's own server-side VAD sensitivity turned down (`agent.py`'s `vad_start_sensitivity`/`vad_prefix_padding_ms`, also new this spike), that same VAD-tuned `FULL` with the XVF3800's `PP_DTSENSITIVE` near-end speech detector, `PP_ATTNS_MODE`, or `PP_FMIN_SPEINDEX=3000`, and `FULL` with the streaming software-AEC second stage at two `filter_length` values (no firmware knob) — all produced false self-interrupts, `PP_FMIN_SPEINDEX=3000` markedly more than baseline, streaming software AEC at the default 2048-sample filter markedly fewer (2 confirmed) but still nonzero, and a 4x longer filter (8192) markedly more again (5/5 confirmed) — the opposite of the predicted direction, so longer is not simply better. Onset-timing analysis (§0.6/§0.7) found false triggers cluster heavily but not exclusively at burst start, and — crucially — real barge-ins cluster there too, so a blanking window alone can't cleanly separate them. The mechanism: residual echo measures at the noise floor by RMS energy (A1's metric) but is still structurally speech-shaped, so Gemini's ASR/VAD hallucinates it into phantom user speech regardless of level; this can happen at any point during sustained playback, not just at burst onset, so no blanking-window duration fixes it alone. `TURN_GATED` (rung 4) ships. `src/jaapje/aec.py` + `scripts/aec_probe.py` remain the hardware-diagnostic harness (offline, batch-only) — except `aec.py`'s `StreamingEchoCanceller`, which *does* run live: wired into `AudioHAL._start_full_duplex`'s callback behind `--software-aec` (default off, `filter_length` overridable via `--software-aec-filter-length`, default 2048 — leave it there until a real sweep says otherwise), using the exact mono chunk about to hit the speaker as the far reference; measured live in §0.9/§0.10, still fails C1 at both filter lengths tried. `src/jaapje/barge_in.py` is the pure, unit-tested policy logic.

**Gemini session lifecycle** (`agent.py`):

- `JaapjeAgent.run_session()` is an outer reconnect loop (2s backoff on error) around `client.aio.live.connect()`.
- Inside a connection: starts the mic stream, spawns `_audio_sender`, and awaits `_receive_messages()` → `_receive_loop()`, which re-enters `session.receive()` whenever its async iterator ends (Gemini Live streams responses in bursts, not one continuous iterator).
- `_receive_loop` branches on `response.go_away` (server-initiated disconnect), `session_resumption_update`, `server_content` (audio/transcripts/`turn_complete`/`interrupted`), and `tool_call` → `_handle_tool_calls`.
- Tool handlers may be sync or async (`_handle_tool_calls` dispatches via `inspect.iscoroutinefunction`, running sync handlers in an executor so they don't block the event loop).
- Free functions (`_receive_messages`, `_receive_loop`, `_handle_tool_calls`, `_play_inline`) are deliberately kept outside the `JaapjeAgent` class so they're testable without a full class instance — this split is an intentional convention, not incidental structure.

**Wake word** (`wake_word.py`, `wakeword-training/`, `configs/`): a custom-trained Dutch ONNX model ("Jaapje") via LiveKit WakeWord — see `docs/spike-7-findings.md` for the underlying evaluation. Three detector implementations share one interface:

- `StubDetector` — deterministic, fires every N frames, used by the harness/CI-style tests.
- `LiveKitWakeWordDetector` — runs the full `livekit-wakeword` ONNX pipeline (mel → embeddings → classifier) every stride over a sliding 2s window.
- `CachedLiveKitWakeWordDetector` — the production-intended variant. Caches the 15 of 16 embedding windows that don't change between strides, computing only the newest one (~12x speedup on Pi 4, ~278ms → ~22ms per prediction). This *requires* the pinned mel front-end (`wakeword-training/melspectrogram.pinned.onnx`, generated by `scripts/patch_mel_pinned.py`) because the stock mel model's global `ReduceMax` normalization breaks the shift-invariance the caching relies on — passing the unpinned mel here silently produces wrong scores on real speech.

**Tools** (`tools.py`): `get_news` fetches public RSS feeds directly (NOS/NRC/Trouw) — this is a simplified stand-in, not the PRD's authenticated Agent-Browser scraping + TTS caching pipeline. `get_weather` is currently a stub (always replies unavailable). `get_time` is fully implemented.

**Personality**: Dutch system prompt loaded from `personality.txt` at the repo root at startup (`__main__.py`); `PERSONALITY_PATH` overrides it. `JaapjeAgent` has a hardcoded Dutch default (`agent.py`'s `PERSONALITY_PROMPT`) when constructed directly, but normal startup requires a readable personality file.

**Memory** — *specified in issue #31, not yet built.* Vocabulary, so terms stay consistent once implementation starts:

- **Memory files** — seven hand-editable markdown files under `memory/`: `books.md`, `newspapers.md`, `people.md`, `person-attributes.md`, `preferences.md`, `notes.md`, and `habits.md`. Dutch content, English `snake_case` keys. See ADR-0001 for why this rather than an agent-memory framework.
- **Preferences vs. habits** — *preferences* are what the user explicitly asked for (written immediately by `setPreference`); *habits* are patterns observed in behavior (written only by the nightly job). Preferences override habits, structurally: different files, different writers.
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
