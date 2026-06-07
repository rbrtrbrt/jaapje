# Jaapje — Domain Glossary

Voice-first AI assistant device for visually impaired users, built on Raspberry Pi.

## Core Concepts

- **Jaapje** — the device and the wake word. The user says "Jaapje" to activate.
- **User** — the visually impaired person interacting with the device. Single user, single device.
- **Agent** — the AI voice personality (Gemini Flash Live) that converses with the User in Dutch.
- **Administrator** — a caregiver or technical contact who manages the device remotely via Tailscale.

## Architecture

- **Single-process Python** — Hardware (PyAudio) and Agent Brain (Gemini Live) run in one process. No inter-process bridge. Audio passes directly between `AudioHAL` and `JaapjeAgent` via in-process queues and callbacks.
- **AudioHAL** — `AudioHAL` class wraps PyAudio for cross-platform audio I/O. Separate input (48kHz) and output (24kHz) sample rates. Two streaming modes: push-based `enqueue_audio()` for playback, callback-based `start_input_stream()` for mic capture. Thread-safe queue bridges PyAudio's C-thread callbacks to asyncio.
- **JaapjeAgent** — orchestrates `AudioHAL` + Gemini Live session + tool dispatch. Multi-turn conversation via re-entrant `receive()` loop. Dependencies injected via constructor: AudioHAL, ToolRegistry, personality prompt.
- **Gemini Live** — bidirectional audio over WebSocket via `google-genai` Python SDK. Audio input via `send_realtime_input(audio=Blob(...))`. Audio output via `inline_data.data` in server responses. Voice Activity Detection configured via `realtime_input_config.turn_coverage`.
- **ToolRegistry** — registers tool handlers by name. Keeps declarations and handlers in sync. `get_news` honors `source` parameter (NOS/NRC/Trouw).
- **Personality** — Dutch prompt loaded from `personality.txt` at project root. Describes "gezellig" (warm/conversational) mode.

## Content Types

- **Book** — an audiobook from Passend Lezen. Downloaded to SSD. Supports seeking and offline playback.
- **Newspaper** — scraped text from NRC.nl or Trouw.nl, read aloud via Gemini TTS. Cached to SSD.
- **Radio** — live stream from NPO etc. Buffered to SSD for pause/seek support.

## Interaction

- **Wake Word** — "Jaapje", detected locally by Porcupine. Activates the Agent.
- **Short-circuit Command** — locally detected phrase like "Jaapje, neem op" that bypasses the LLM round-trip for time-critical actions.
- **Personality** — the Agent's conversational style. Two modes: **Kort** (brief/functional) and **Gezellig** (warm/conversational). Default: gezellig.

## Persistence

- **Memory** — human-readable markdown files in `/home/jaapje/memory/` storing book progress, contacts, preferences, habits, etc.
