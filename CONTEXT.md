# Jaapje — Domain Glossary

Voice-first AI assistant device for visually impaired users, built on Raspberry Pi.

## Core Concepts

- **Jaapje** — the device and the wake word. The user says "Jaapje" to activate.
- **User** — the visually impaired person interacting with the device. Single user, single device.
- **Agent** — the AI voice personality (Gemini Flash Live) that converses with the User in Dutch.
- **Administrator** — a caregiver or technical contact who manages the device remotely via Tailscale.

## Architecture

- **Hardware Layer** — Python process on the Pi. Owns microphone, buttons, GPIO, audio I/O. Runs Porcupine for wake word detection. Thin and stable.
- **Agent Brain** — TypeScript/Bun process. Owns Gemini Live, content pipelines, phone control, memory, admin panel. Contains 80%+ of logic.
- **Transport** — WebSocket (JSON) between Hardware Layer and Agent Brain. Bidirectional: Hardware Layer emits events (wake word, button press, incoming call), Agent Brain sends commands (play audio, stop, set volume).
- **Audio Pipeline** — Python owns PipeWire entirely. TypeScript sends high-level commands ("play file X from position Y", "seek -15s", "stop"). Python translates these into PipeWire operations. TypeScript never touches audio directly.
- **Gemini Live Audio Path** — Mic audio flows through Python → WebSocket → TypeScript → Gemini Live. Response audio flows back the same path. Python is a dumb audio I/O module; TypeScript is the sole orchestrator of the conversation.
- **WebSocket Protocol** — Semantic, intent-level. TypeScript sends commands like `playBook`, `playTTS`, `playRadio`, `seek`, `stop`, `setVolume`. Python emits events like `wakeWordDetected`, `buttonPressed`, `incomingCall`, `playbackFinished`. Python maps commands to PipeWire internally; TypeScript never sees PipeWire-level details.
- **Interruption Logic** — TypeScript owns the audio state machine. All interruption rules (call pauses book, wake word pauses playback, etc.) live in TypeScript. Python reports events; TypeScript decides what to pause/resume and sends commands back. Python never acts autonomously on audio state.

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
