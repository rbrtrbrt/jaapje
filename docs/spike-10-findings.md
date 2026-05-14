# Spike #10: Gemini Live Audio Chat with Tool-Calling Support

**Status**: Complete
**Date**: 2026-05-05

## Research Questions & Answers

### 1. Can Gemini Live (bidirectional audio) coexist with tool-calling in the same session?

**Yes.** The Gemini Multimodal Live API supports both bidirectional audio streaming and function/tool calling within the same WebSocket session. When a tool call is triggered, the model pauses audio generation, executes the tool, receives the response, and resumes audio output with the tool's result incorporated into the spoken response.

### 2. What is the minimal viable setup to get audio in/out with Gemini?

**Tech Stack:**
- **SDK**: `google-genai` (Python, v1.75.0) — the official Google GenAI Python SDK
- **Runtime**: Python 3.14
- **Model**: `gemini-3.1-flash-live-preview` (Google AI endpoint)
- **Audio input**: 48kHz, 16-bit, mono PCM (PyAudio from macOS/Linux mic)
- **Audio output**: 24kHz, 16-bit, mono PCM (Gemini native output rate)
- **Transport**: WebSocket (managed by SDK's `client.aio.live.connect()`)

**Dependencies**: `google-genai`, `pyaudio`, `httpx`, `python-dotenv`. Project managed by `uv`.

### 3. How does tool-calling integrate with the audio stream?

The flow:
1. Client sends audio via `session.send_realtime_input(audio=Blob(...))`
2. Gemini processes and may decide to call a function
3. Server sends a `LiveServerMessage` with `tool_call.function_calls[]`
4. Client executes the function locally and builds `FunctionResponse[]` objects
5. Client calls `session.send_tool_response(function_responses=...)`
6. Gemini resumes audio generation incorporating the tool result

**Key finding**: The audio stream is **not interrupted** by tool calls from the server side. Gemini stops generating audio, waits for the tool response, and then continues the turn. No audio artifacts or gaps are introduced.

### 4. What tool definitions are needed for the MVP?

Defined three tools:
- `get_news` — Fetches latest RSS headlines from NOS, NRC, or Trouw based on `source` parameter. Returns a Dutch text summary.
- `get_time` — Returns current Dutch date/time. No parameters needed.
- `get_weather` — Honest stub that says weather isn't available yet. Real API planned for later.

Tool definitions use the `FunctionDeclaration` type with OpenAPI-compatible `Schema` parameters. Managed by a `ToolRegistry` class that keeps handler names in sync with declarations.

### 5. How to handle tool execution latency while keeping the conversation natural?

- Gemini naturally pauses and resumes — no explicit latency handling needed
- The model acknowledges tool execution implicitly (e.g., "Laat me even het nieuws voor je ophalen..." then reads results)
- Sync tool handlers run in `loop.run_in_executor(None, ...)` to avoid blocking the event loop
- All tool handlers are async-first

## Implementation

### File Structure
```
src/jaapje/
  __init__.py           — Package marker
  __main__.py            — Entry point: CLI args, dotenv, signal handling, composition root
  agent.py               — JaapjeAgent: orchestrates AudioHAL + Gemini Live + ToolRegistry
  audio.py               — AudioHAL: PyAudio wrapper (cross-platform audio I/O)
  tools.py               — ToolRegistry + declaration + handler functions
  test_audio.py          — Smoke test: list devices, record, play tone

personality.txt           — Dutch personality prompt (loaded at startup)
pyproject.toml            — Project metadata, deps, ruff, pyright config
Taskfile.yml              — Task runner (setup, lint, fmt, typecheck, start, test-audio)
```

### Architecture Decisions

1. **Single-process Python**: No Python/TypeScript split. Hardware (PyAudio) and agent brain (Gemini Live) run in the same process. No WebSocket bridge needed — audio passes directly between `AudioHAL` and `JaapjeAgent` via in-process queues.

2. **SDK over raw WebSocket**: Using `google-genai` Python SDK instead of raw WebSocket connections gives us typed messages, automatic reconnection, and proper tool-calling support.

3. **Re-entrant receive loop**: The `receive()` iterator completes after each model turn. The loop wraps `async for response in session.receive()` in a `while True` to re-enter after turn completion — enabling continuous multi-turn conversation.

4. **Voice Activity Detection**: Configured via `realtime_input_config.turn_coverage = TURN_INCLUDES_ONLY_ACTIVITY`. Input/output audio transcription enabled for debugging.

5. **Audio sample rates**: Mic input at 48kHz (macOS native), Gemini output at 24kHz. Separate input/output rates in `AudioConfig`.

6. **Personality prompt**: Loaded from `personality.txt` in project root. Injected into `JaapjeAgent` constructor, defaulting to a built-in Dutch prompt.

7. **Architecture refactored for testability**: `AudioHAL` injected into `JaapjeAgent` via constructor. Tool dispatch extracted into `ToolRegistry`. Receive/tool-handle logic extracted to free functions. Signal handler uses `loop.call_soon_threadsafe()` instead of blocking in the handler.

### What Works

- [x] Gemini Live WebSocket connection via `google-genai` Python SDK
- [x] Bidirectional audio streaming (mic → Gemini → speaker)
- [x] Tool declarations sent as part of session config
- [x] Tool calls received and executed (get_news fetches real NOS headlines)
- [x] Tool responses sent back (Gemini incorporates results into spoken response)
- [x] Audio playback via PyAudio HAL
- [x] Audio capture via PyAudio HAL (callback-based, thread-safe queue bridge)
- [x] System instruction (personality prompt) in Dutch
- [x] cross-platform PyAudio HAL (CoreAudio on macOS, ALSA/PipeWire on Linux)
- [x] Device selection via `--input-device N` flag
- [x] Continuous multi-turn conversation (re-entrant receive loop)
- [x] Input/output audio transcription (shows what user and model said)
- [x] Linting/formating via ruff, type-checking via pyright (strict mode)
- [x] `source` parameter honored in `get_news` (NOS, NRC, Trouw)

### What's Not Implemented (by design)

- [ ] Wake word detection (Porcupine — TBD)
- [ ] Real weather API integration (stub only)
- [ ] Web admin panel (FastAPI + frontend — TBD)

## Running

**Prerequisites (macOS):**
```bash
brew install portaudio
```

**Setup:**
```bash
cp .env.example .env          # add your GEMINI_API_KEY
uv sync --dev
```

**Run:**
```bash
task start -- --input-device 3   # use device index 3 (MacBook Pro Microphone)
# or: uv run python -m jaapje --input-device 3
```

**Checks:**
```bash
task lint        # ruff check
task fmt         # ruff format
task typecheck   # pyright
task check       # all of the above + test-audio
```

**Platform support:**
- **macOS**: PyAudio uses CoreAudio backend.
- **Linux/RPi**: PyAudio uses ALSA/PipeWire backend.
- **Same code, zero platform-specific branches.**
