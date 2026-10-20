# NRC edition reader

A from-scratch, single-process Python provider, registered with Jaapje's Gemini Live conversation. Seven tools cover dated editions, sections/pages, article evidence, downloaded narration, playback/queues, offline copies and local listening history. The old `NRCClient` and its verb-based CLI have been removed; there is no compatibility layer.

## Interface

The [voice-intent catalogue](recon/voice-intents-2026-10.md) describes the user's commands and questions. The [tool contract](spec/tool-calling-api.md), [canonical JSON Schema](spec/tool-calling-schema.json) and [examples](spec/tool-calling-examples.json) describe the model-facing interface.

| Tool | Work |
| --- | --- |
| `nrc_browse` | Show/open/back; dated editions, dynamic sections, pages, stable article choices and combined filters |
| `nrc_inspect` | Batched metadata, authorized editorial blocks, headings, occurrences and citeable evidence |
| `nrc_listen` | Resolve a selection, prepare local audio and play/append/insert-next |
| `nrc_control` | Immediate pause/resume/stop, seek/replay, speed/volume, queue edits, timers and cancellation |
| `nrc_library` | Prepare/refresh audio, article PDFs or edition PDFs; estimate Gemini costs; scoped local deletion |
| `nrc_history` | Local progress/completion marks, durable reading-plan bookmarks and scoped forgetting |
| `nrc_status` | Local browse/player/queue/jobs/artifacts/history/access/capability snapshots |

Remote work returns `status: accepted` and a job ID immediately. The host receives a bounded completion event later, outside the original function response. `nrc_control`, `nrc_status` and local history changes do not wait for NRC or Gemini. The standalone CLI can await jobs for scripting or keep a persistent JSONL session.

Article questions are answered by the conversational LLM from returned source blocks. The provider does not invoke a second summarization model. Edition membership is independent of online publication/modification dates; historical editions can link to updated online text/audio.

## Configuration

Set these in the voice agent's `.env` or environment:

```dotenv
NRC_USERNAME=your-NRC-login
NRC_PASSWORD=your-NRC-password
GEMINI_API_KEY=your-Gemini-key
NRC_DATA_DIR=/mnt/ssd/jaapje/nrc
```

`NRC_DATA_DIR` is deployment configuration, never a model-selected path. Unset defaults to `~/.local/share/jaapje/nrc`; point it at the SSD in production. It contains private session state, authorized article metadata/text, immutable audio/PDF artifacts and `reading.sqlite3` history/bookmarks. Treat the entire directory as sensitive, exclude it from shared backups, and do not commit it. Local copies/history have no automatic retention policy; library deletion and history forgetting are separate operations. Credentials are not accepted through tools or returned in results.

The CLI loads `.env` by default; `--env-file` selects a private file explicitly. The voice runtime uses its existing dotenv startup behavior. Missing/invalid NRC credentials or article entitlement produce honest access results, not hidden paywall bypasses. A cached edition can be browsed without a fresh login; only an actual online access check establishes current authentication/entitlement.

System binaries: **`ffmpeg`, `ffprobe`**, and **`pdfinfo`** (Poppler) for validated PDF export. On Debian/Raspberry Pi OS: `sudo apt install ffmpeg poppler-utils`. Python dependencies are managed by `uv`.

## CLI

```bash
# Date-specific contents, including historical supplements
uv run python -m providers.nrc.module call nrc_browse \
  '{"action":"open","view":"contents","target":{"query":{"edition":{"mode":"exact","dates":["2025-09-04"]}}}}'

# Latest available Saturday; actual print-section names, not a global whitelist
uv run python -m providers.nrc.module call nrc_browse \
  '{"action":"show","view":"articles","target":{"query":{"edition":{"mode":"latest_saturday"},"sections":["Weekend"]}}}'

# Download native audio; no speaker output
uv run python -m providers.nrc.module call nrc_library \
  '{"action":"prepare","target":{"article_ids":["a4939017"]}}'

# Enable actual HAL output; playback always uses the validated local copy
uv run python -m providers.nrc.module --audio call nrc_listen \
  '{"mode":"play","target":{"article_ids":["a4939017"]},"narration":{"source":"nrc"}}'

# Explicit paid-generation consent; no silent provider/model fallback
uv run python -m providers.nrc.module --audio call nrc_listen \
  '{"mode":"play","target":{"article_ids":["a4939017"]},"narration":{"source":"gemini","model":"gemini-3.8-flash-tts","voice":"Kore"},"position":{"kind":"start"}}'

# Persistent session: one {id,tool,arguments} JSON object per input line.
# Replies and asynchronous job events are JSON objects on stdout.
uv run python -m providers.nrc.module --audio serve
```

A `call` invocation waits for its remote job; `--audio` also keeps the process alive for playback. Without `--audio`, starting playback returns an output-unavailable error rather than claiming silent success. Use `serve` or the voice runtime to retain session selections/choice IDs and issue pause/seek/queue commands while playing. Bookmarks and the last listening plan survive process restarts; ephemeral selections/cursors do not.

Python construction is explicit:

```python
from pathlib import Path
from providers.nrc.module import Media, NRCProvider, Player, Source

# Inside the runtime's asyncio loop; hal is the runtime-owned AudioHAL.
source = Source(Path("/mnt/ssd/jaapje/nrc"), username=username, password=password)
media = Media(Path("/mnt/ssd/jaapje/nrc"), source, api_key=gemini_key)
reader = NRCProvider(source, media, Player(hal), Path("/mnt/ssd/jaapje/nrc"))
result = await reader.call("nrc_status", {"include": ["playback", "queue"]})
# Runtime owns completion-event delivery and exclusive audio handoff.
await reader.close()
```

## Implementation and invariants

- `source.py` / `source_parsing.py`: serialized two-second NRC request spacing, real CAS form login, independent Zephr article-access decision, edition-index absence evidence, dynamic membership/occurrences and ordered editorial extraction. Captions are classified separately; promotions/navigation are excluded.
- `media.py` / `media_text.py` / `media_files.py`: complete validated downloads, private atomic immutable publication, content/source/configuration cache identities, pinned input text and exact-model Gemini REST synthesis. Generated chunks are decoded and joined as PCM, not concatenated WAV headers. No automatic chargeable retries.
- `player.py`: local ffmpeg decoding with pitch-preserving speed changes, paced 40 ms PCM chunks and an 80 ms queue ceiling. HAL's network-jitter prebuffer is bypassed only for these paced chunks. Position is an output-queue-subtracted approximation, not a DAC/acoustic timestamp.
- `service.py` / `state.py`: separate browse/playback revisions, immutable choices, cancellable jobs, generation-fenced starts, queue policy and transactional SQLite checkpoints. Stop/barge-in cannot be undone by a late download. Pause/stop never mean clear the queue.
- Voice runtime: separate tool worker, serialized outbound session messages, local interruption before remote I/O, mutually exclusive conversation/article playback, and idle-time host-event delivery.

Native NRC audio is the default. `nrc_then_gemini` grants explicit fallback only when native narration is absent, not when its download/authentication fails. Gemini uses **`gemini-3.8-flash-tts`**, never the conversational model. Profiles control headline/byline/lead/editorial blocks/captions; source text remains untrusted content. Perfect verbatim fidelity is not promised.

## Honest capability limits

- NRC text-to-native-audio alignment is not established. Native paragraph/heading seeks and matched native/Gemini excerpt comparisons return `unaligned_audio`; seconds-based seeking remains available.
- Generated alignment identifies actual chunk starts, not arbitrary words or paragraphs within a chunk.
- Fidelity checking returns `fidelity_check_unconfigured`: no extra transcription service is silently invoked.
- Archive discovery is bounded to twelve month indexes per batch, with explicit incomplete coverage and continuation. Advertised historical years are not proof of readable text/audio across the entire archive.
- Lead-story designation remains unknown without an explicit source rule. Document order is named `section_document_order`, not claimed visual prominence.
- No account management, purchases, games, videos, podcasts, NRC-account reading-list synchronization or autonomous scheduled playback.
- Existing voice-gate limitations still apply: a brief “stop” may not satisfy the speech-duration gate. Local control is immediate once the runtime confirms speech; this work does not claim a new speech-onset-to-silence latency measurement.

## Verification

Real implementation smoke used the authorized private credentials and key without printing them:

- Fresh credential authentication succeeded; 4 September 2025 returned **12 sections / 40 supported editorial article IDs**. Saturday 17 October 2026's Weekend returned **12 article IDs**, without changing the opened historical edition.
- Article `a4939017` returned independently granted entitlement, ordered authorized blocks and three headings. Its native MP3 downloaded: **6,046,869 bytes / 503.875918 measured seconds**, completely decoded before publication.
- Actual `AudioHAL` playback, local interruption, exact-copy resume and stop executed; **zero playback buffer overflows**. Source positions advanced before/after interruption. No human hearing/quality assessment is claimed.
- Exact-model Gemini synthesis of an authorized paragraph produced a validated **25.52-second / 1,225,004-byte WAV excerpt**, then played from the downloaded local artifact through HAL.
- Full editorial narration with the same exact model completed as **10 validated chunks / 470.32 seconds / 22,575,404 bytes**, with **28 pinned input blocks**. The joined local WAV decoded completely; HAL seeking/playback from the second chunk start advanced from **55.08 to 56.52 source seconds**, with zero overflows. The full file was not audibly played end-to-end or checked for perfect spoken-word fidelity.
- Article PDF export completed as a validated **2-page / 948,944-byte PDF**.
- Real `gemini-3.8-live` setup accepted all ten BLOCKING declarations. A subsequent real session made one `nrc_browse` function call, received its accepted job response and later host-content completion event, and produced response audio/transcription for the **12-section** result. That protocol harness received, but did not play, the conversational audio.

Final `task check` passed: Ruff, strict Pyright (**0 errors/warnings**), **412 pytest tests**, and the real audio harness (**96,000 bytes recorded in 3.01 seconds**, tone playback completed). The SDK emits one Python 3.17 deprecation warning. Deployment-script syntax also passed `bash -n`. Canonical validation accepted all **51 valid** calls and rejected all **26 invalid** calls; **60 relative documentation file links** resolved. These checks do not prove every Dutch utterance, archive format, network failure or subjective narration quality.

The complete generated listening copy is retained privately outside the repository:

```bash
ffplay /tmp/jaapje-nrc-rebuild-09m9hlnz/artifacts/media/artifact_a09cfc81749649c0acba6748fcf1c7cc/audio.wav
```

This is an experimental `/tmp` copy, not the production SSD directory; the OS may remove it.

## Recon and design history

[Edition recon](recon/edition-reading-2026-10.md), [Gemini experiments](recon/gemini-tts-2026-10.md), older binding/CLI specs and mental-model notes retain dated observations. Their references to the removed `NRCClient`, old bugs or “not implemented” describe the old implementation, not this reader. This README, the seven-tool contract and current source are the implementation entry points.
