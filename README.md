# Jaapje

Voice-first AI assistant device for a visually impaired user, built on a Raspberry Pi 4.

Jaapje is a custom hardware device — a Pi in a lasercut plywood enclosure with a speaker, USB microphone array, tactile buttons, and a repurposed Android phone — designed to let a 92-year-old, practically blind user listen to audiobooks and newspapers, make phone calls, stream radio, and chat, entirely by voice. No screen, no menus. The full problem statement, user stories, and architecture decisions live in the PRD: **[GitHub issue #1](../../issues/1)**.

## Status

R1 implementation is integrated on branch `r1`; it is not yet a physically qualified deployment. Current evidence and open device/live gates are recorded in the [release ledger](docs/memory-release-acceptance.md).

- Local **“Jo Jaapje”** activation with disconnected idle listening, a bounded command buffer and multi-turn Gemini conversations. End-to-end wake and acoustic qualification remains open.
- Voice tools for time, memory, conversation/content ownership, Passend Lezen and local music. Weather/RSS and direct `nrc_*` voice bindings are removed.
- A standalone NRC edition reader remains available as a separate CLI/library, not the R1 voice route. See its [provider interface](providers/nrc/README.md).
- Structured runtime health, opt-in private JSONL transcripts (or the SSD diagnostic profile that feeds habit learning), and bounded SIGINT/SIGTERM/resource cleanup. See [runtime operations and verification](docs/issue-34-runtime-operations.md).
- Agent memory (spec #31) as hand-editable Markdown, one directory per domain, with a filename index, on-demand `readMemory` and pin-controlled initial context. See "Memory" below.
  - Typed preferences include supported reading speeds, personality, newspaper choice and remembered shared speech/reading volume; music attenuation remains separate.
  - People (#45, #46): "het nummer van Wim is 06 12345678" is stored by `setPersonFact` in one file per person, found by full name, nickname or relationship; ambiguous names are asked about, never guessed. Name changes rename the file safely.
  - Notes (#47): "Onthoud dat de tandarts morgen belt" becomes a pinned, numbered note with a real date (`addNote`); "vergeet dat" removes exactly that note (`removeNote`).
  - Book/chapter/newspaper progress is projected from canonical provider history, not model-written. Exact source identities, corrections and backward seeks survive; chapter completion never implies whole-book completion. User annotations are separate from managed fields.
  - Supervised nightly/manual habit learning uses the SSD diagnostic log, editable mission and deterministic protected merge. Hermetic evaluation does not establish extraction quality on real user logs; those semantic gates remain open.
- Tailnet-only administration includes bounded sanitized logs, actual playback status, memory/preferences/mission editing, canonical progress corrections, manual analysis, confirmed restart and explicit two-route audio diagnostics. Local Chromium/fake-output checks are not deployed tailnet or acoustic acceptance.
- Optional caregiver conversation audio on SSD, off initially, with a persistent **Gesprekken** admin switch and private transcript/WAV inspection. Audio records active interactions only; it is separate from text/learning and has its own retention. See [recording controls and limits](docs/admin-panel.md#conversation-recording-and-inspection-117).

Phone calls, radio, physical controls and final on-device wake/reading/music/AEC qualification remain outside the implemented runtime evidence. See [the R1 acceptance map](../../issues/67) and [runtime limits](docs/issue-34-runtime-operations.md#r1-local-activation-and-outage-lifecycle); historical component trials do not qualify the new lifecycle.

## Tech stack

- **Python 3.14**, single-process production runtime — no TypeScript, no Bun, no separate services. Vendored examples may contain other languages.
- [`google-genai`](https://pypi.org/project/google-genai/) 2.x for the Gemini Live API (`gemini-4-live` by default), bidirectional audio + tool calling over one WebSocket session.
- `pyaudio` for audio I/O, `livekit-wakeword` 2.x for local streaming ONNX wake detection.
- `httpx` for Passend Lezen, authorized headless Chromium for Dedicon reader text, `mutagen` for local music tags, and `ffmpeg`/`ffprobe` for local media. The standalone NRC binding retains `curl-cffi`, `selectolax`, JSON Schema and Poppler validation.
- `uv` for dependency management, `ruff` for lint/format, `pyright` (strict mode) for type checking, [Task](https://taskfile.dev) as the command runner.
- Target deployment: Raspberry Pi 4, remote-managed over Tailscale.

## Getting started

Requires Python 3.14, [`uv`](https://docs.astral.sh/uv/), and [`task`](https://taskfile.dev). Production startup requires the pinned XVF3800 firmware/DSP preflight and the bundled wake model. Stop both services before changing the shared checkout or environment. Do not run live microphone/playback trials without the user's explicit approval.

```bash
task setup                      # uv sync --dev
cp .env.example .env            # then fill in GEMINI_API_KEY
task start -- --input-device XVF3800 --output-device XVF3800
```

Startup prints available audio devices after hardware preflight. Explicitly select `XVF3800` for both input and output: the HAL enables its full-duplex route and extracts processed ASR channel 1 only when both selected device indices are equal. Leaving either flag unset does not infer a shared device from the system defaults. Indices are accepted, but prefer names because ALSA indices shift across a USB re-plug.

Content tools require an explicit private SSD `--data-dir`/`JAAPJE_DATA_DIR`; without it, local wake/time/memory remain available without installing phantom reading/music tools. Use [DEPLOYMENT.md](DEPLOYMENT.md) for content roots, credentials, rights/TTS authorization, the common Testing/Production supervisor and rollback. Missing Passend Lezen credentials are source-local unavailability, not a reason to disable local music or administration.

Startup listens locally: say **“Jo Jaapje”** to authorize one connection.
“Jaapje” alone is the assistant's name, not a wake command. `--wake-model`
and `--wake-threshold` override `JAAPJE_WAKE_MODEL` and `JAAPJE_WAKE_THRESHOLD`;
the defaults are `wakeword-training/jo_jaapje.onnx` and `0.80`. The model includes
its own audio front-end and requires LiveKit WakeWord 2. A missing model stops startup.

`--model` selects the Gemini Live model, overriding `JAAPJE_GEMINI_MODEL` in the environment or `.env`. Unset uses `gemini-4-live`. Startup logs the selected model and installed SDK version; rejected model/access/configuration stops with an error, never a fallback. Jaapje uses [Gemini 4 Live's default fast mode](https://aistudio.google.com/docs/models/gemini-4-live#migrating) for blocking tools.

```bash
# Default Gemini 4 Live
task start -- --input-device XVF3800 --output-device XVF3800
# Override an older model pin in .env
task start -- --model gemini-4-live --input-device XVF3800 --output-device XVF3800
```

The [Gemini 3.8 spike findings](docs/spike-35-gemini-38-findings.md) compare older models, not Gemini 4 Live. Repeat acoustic acceptance before promotion. For time questions Jaapje supplies the exact Dutch wording in Europe/Amsterdam time; check the spoken answer against the tool result.

Capture is process-owned: it continues locally while idle or playing content, without an idle Live session or microphone upload. Wake pauses content before cloud setup. Failed/lost Live ends that interaction without request replay; fresh activation is required after availability returns. Shared-device capture/output uses one duplex stream; unsafe teardown refuses reuse until restart.

Playback storage preallocates **50 MB (50,000,000 bytes)** of RAM per `AudioHAL`, storing mono 16 kHz PCM16—about 26 minutes of queued audio. Stereo duplication happens only at hardware rendering. This replaces the trial's 30-second bound; overflow still discards the oldest queued audio. The deliberate pacing/backpressure/overflow policy remains [issue #41](../../issues/41).

Model playback uses `--playback-prebuffer-ms 800` by default, independently of the speech gate's **captured-input** pre-roll. It waits for that much queued model PCM before starting or restarting after confirmed mid-turn starvation; a completed short reply is released without reaching the threshold. Use `--playback-prebuffer-ms 0` to disable this wait. Larger values trade initial/restart latency for more tolerance of uneven delivery; this is not a measured jitter-improvement claim. Durations round up to whole hardware PCM frames and must fit the existing 50 MB buffer; invalid settings fail before hardware/network access. Prebuffer silence is not an underrun or physical playback activity, and interruption clears waiting audio immediately. Overflow policy and gate calibration are unchanged. See [playback policy and supervised comparison](docs/issue-34-runtime-operations.md#issue-38-playback-prebuffer), including an unresolved long wait for the answer after interruption in the 800 ms trial.

Static XVF3800 preflight validates configuration, not filter convergence. The process monitor counts only emitted model audio across activations; cues, announcements, reading and music never warm it up. See [live AEC convergence](docs/issue-34-runtime-operations.md#issue-37-live-aec-convergence).

Jaapje uses the female **Tova** voice (`en-us-tova`) for conversations and all
prerecorded system announcements. Live speech is set to Dutch (`nl-NL`).
Tova requires the [extended voice library](https://aistudio.google.com/docs/live-api/capabilities#change-voice-and-language);
switching only the model back to Gemini 3.8 Live is not a supported rollback.
Newspaper narration uses distinct voices: **Kore** for Trouw and
**Sulafat** for NRC (both female). Publication identity determines the narrator;
the assistant voice is reserved rather than reused. Audiobooks keep their original
recorded narrator. Voice/model fallback is not automatic.

Say **“Jo Jaapje, hoe laat is het?”** in one breath. The rising beep acknowledges a local wake, not a ready connection. Keep speaking through it. The falling cue ends the interaction after allowed model drain. Capture retains a bounded wake utterance (up to 20 seconds) including the wake phrase. If Jaapje asks **“Sorry, wat zei je?”**, just repeat the question, without another wake. Six seconds without a reply closes the interaction locally. Missing frames or overflow still require a fresh wake. Wait until local announcements finish before saying “Jo Jaapje”: wake detection ignores microphone input during them. Opening cue failure within the two-second bound remains fatal. See [activation/outage lifecycle and limits](docs/issue-34-runtime-operations.md#r1-local-activation-and-outage-lifecycle).

If something is paused, say **“Jo Jaapje”** alone to hear a resume offer.
Answer **“Ja, graag”** to accept, or ask a different question to leave it paused.
If Jaapje asks which source, name it. **“Jo Jaapje, ga verder”** requests
continuation directly. The closing cue comes before playback; a failed start
gets a separate spoken message.

Say **“Dank je, tot ziens”** or **“Beëindig het gesprek”** to end a conversation.
The falling beep confirms closure. Just **“bedankt”** or **“stop”** leaves room
for another question.

Capture uses 640 samples at 16 kHz (40 ms). For quiet commands after a wake, Jaapje checks a second, quieter speech boundary without lowering the interruption threshold. During playback the sustained gate defaults to -26 dBFS / 600 ms window / 280 ms active / 800 ms pre-roll. A brief hiss followed by a voiced sound (as in “Stop”) can also interrupt, with up to 400 ms pre-roll. This is not word recognition. Jaapje clears playback locally before waiting for Gemini. The confirmation log measures captured PCM duration, **not** audible stop latency or successful recognition. See [runtime operations](docs/issue-34-runtime-operations.md#r1-local-activation-and-outage-lifecycle).

Text persistence is off by default. To enable it on the SSD, add `--transcript-dir /mnt/ssd/jaapje/transcripts`; the learning deployment instead uses the SSD diagnostic profile `--diagnostic-log-dir /mnt/ssd/jaapje/logs --diagnostic-mount /mnt/ssd` (12 months/5 GB, nothing written if the SSD is not mounted). `--no-transcripts` explicitly keeps persistence and learning disabled. Interactive terminal output still contains conversation text. See [privacy, retention, health reports, shutdown, and the known audible barge-in limit](docs/issue-34-runtime-operations.md) before deploying under a supervisor.

Conversation audio is independently opt-in through **Gesprekken**, after configuring
`--conversation-recording-dir` and `--conversation-recording-mount` (the service
template supplies per-instance SSD paths). Enabling starts with the next activation;
disabling stops new audio immediately and retains old recordings. Stereo WAV separates
processed microphone (left) from actual rendered speech/cues (right), with approximate
timing and honest gap/interruption metadata. No continuous idle-room recording, no
archive of generated-but-unplayed replies, no new cloud transcription/learning source.
Audio defaults to 14 days/20 GiB; text keeps its independently configured policy.
`--no-transcripts` is not an audio-off switch. Obtain participants' consent before use.

### Memory

```
memory/                                     # configurable human-editable root
├── people/_Willem Janssen_Wim_(zoon).md    # one person per file (setPersonFact)
├── books/<boekrecord>.md                  # trusted provider projection + user annotations
├── preferences/_defaults.md, _kranten.md … # fixed topics (setPreference/setPersonality)
├── notes/_12 Tandarts.md                   # one note per file (addNote/removeNote)
├── habits/_dagritme.md, kranten.md …       # fixed topics, nightly job only (+ .bak)
├── person-attributes.md                    # attribute vocabulary (setPersonFact)
├── newspapers.md                           # provider-derived edition/article progress, 7 days
└── .state/                                 # --memory-state-dir: bookkeeping, not memory
```

A leading `_` pins a file. There are no single all-people or all-habits memory files and no generic memory-writing tool.

`--memory-root` (then `JAAPJE_MEMORY_ROOT`, default the repo's gitignored `memory/`) selects the Markdown memory directory. Startup creates the domain directories, empty preference/habit topic files and `person-attributes.md`, without overwriting anything. Explicit preferences live in `memory/preferences/` (`_defaults.md` for personality and default newspaper, `_kranten.md`/`_boeken.md` for speeds); a leading `_` loads the file into every session. Shipped defaults (gezellig, Trouw) are never written there. Edit these files by hand; a line starting `- !!!` is protected from voice changes and `- xxx` marks a rejected value. Changes apply at the next connection.

Every connection gets the deterministic filename index and usable pinned bodies except book bodies. Book files remain on demand through `readMemory` even when pinned; only trusted player progress summaries are included automatically. Other unpinned records remain on demand, with a read-before-first-answer instruction for unpinned defaults. Playback consumers resolve canonical typed preferences independently of pinning. Raw reads refuse dotfiles, backups, subdirectories, symlinks and paths outside indexed domains.

Memory domains share one filename-escape convention: only the domain's reserved characters are decoded, so unrelated percent text in caregiver-created names stays literal. Calendar dates use `Europe/Amsterdam` regardless of the machine's timezone; stored timestamps remain UTC.

Habits occupy six fixed topics (`kranten`, `boeken`, `radio`, `telefoon`, `dagritme`, `bediening`). Only nightly analysis writes learned habits. Explicit `!!!` protects authority; `xxx` rejects; `???` proposals and `~~~` tentative lines stay hidden even beside `!!!`. Accept removes only `???`, leaving tentative review separate. Promotion needs three distinct source dates including independent unprompted evidence; protected bytes never expire. See [marker and reset semantics](docs/admin-panel.md#editing-markers-pinning-and-reset).

People live in `memory/people/`, one file per person named `[_]Full name[_Alias…][_(relationship)].md`, e.g. `_Willem Janssen_Wim_(zoon).md`; facts (`- phone: +31612345678`) stay inside the file, never in the name. A literal `%`, `_`, `(` or `)` in a name is written as `%25`, `%5F`, `%28`, `%29`. `setPersonFact` validates `phone` and `birthday`, accepts any other attribute as text and appends unknown attribute names to `person-attributes.md` with a provisional description for you to refine or merge by hand. A new full name or relationship, or an extra nickname, renames the file and updates the matching `- full_name:`/`- relationship:`/`- aliases:` line, keeping the leading `_`; it never overwrites another file. You may also rename a file (or add/remove the leading `_` to pin/unpin it) by hand; Jaapje sees the new name on its next lookup or connection. If you rename a person's file, update those lines too: while the file name and the lines disagree, Jaapje refuses to change that person and reports it, rather than renaming it back.

Notes are pinned numbered records with trusted input UTC timestamps and Amsterdam-relative dates; ambiguous weekdays require clarification. Allocation and call deduplication are operational state, not indexed memory. IDs are never reused, including after deleting all notes. Unexpected initialized-state loss/corruption refuses affected writes until explicit conservative repair; deleting state is not a reset.

Book/chapter records and `newspapers.md` are regenerable projections of canonical Passend Lezen history. Current summaries use the actual reader/source identity, not titles or latest timestamps. Unknown metadata remains unknown; backward seeks require newer revisions, corrections retain provenance, and exact chapter scope cannot imply whole-book completion. Managed fields are not raw-editable; use validated provider operations or the browser's **Voortgang** page. Projection deletion never clears canonical history, and rebuild preserves surviving user annotations.

The nightly job merges new observations deterministically: one observation day counts once however often it is replayed, a new habit starts tentative (`~~~`), a contradicting habit is added as a hidden candidate that replaces the old line only after three separate days (both lines stay in the file; again at least one day must not be only answers to Jaapje's suggestions), and `!!!`/`xxx` lines are never changed. Before replacing a topic it saves the exact previous text as `<topic>.md.bak` (never read back as memory), and it publishes nothing if any habit file changed since it read them. Deleting a learned line (or the job expiring a tentative one) keeps it from being relearned from the same old conversations; that bookkeeping lives in `habits.md` in the operational-state directory (default `memory/.state`), not among your memory files.

Keep hidden initialization/high-water markers together with configured operational state in backups. Losing state after all habits expire/reset still fails closed; explicit repair establishes a conservative domain-wide replay floor, never reconstructed history.

`habit-mission.txt`, next to `personality.txt`, supplies editable English scope guidance for habit extraction (quoted user utterances and example candidate texts stay Dutch; candidate text is always written in Dutch). It starts broad across the six fixed topics, preserves conditions and names, proposes the patterns it sees (new habits stay tentative until corroborated), allows sensitive and inferred conclusions only as flagged `???` proposals, and counts heard `ja`/`nee` answers to Jaapje's suggestions. Whether a candidate is sensitive or inferred is the model's best-effort judgement; only `???` inherited from a cited `???` line is enforced by code. The code—not this file—owns the evidence rules, schema, permissions and merge thresholds; changing the mission cannot grant new write access.

Every application write holds `memory/.lock` (`flock`). Take it while editing so a voice change cannot interleave, e.g. `flock memory/.lock nano memory/preferences/_defaults.md`; voice writes then report that the memory is busy. An editor that ignores the lock cannot be made transactional: its edit is detected only if it saves before a write's final revision check, and a later save can overwrite a voice change made in between.

Renames use durable intents and revision checks, preserving person identity/pinning and refusing destination overwrite. Interrupted or conflicting intents remain visible and block affected writes until deliberately repaired; do not delete the journal as an automatic remedy. The safe rename primitive requires hard links (for example ext4). See [admin repair and SSH-editing limits](docs/admin-panel.md).

### Admin panel

The panel binds only the configured Tailscale interface (`tailscale0`, port `8080` by default); missing binding degrades panel health without a public fallback. Script-free forms use same-origin/CSRF checks and expected revisions. Raw edits preserve markers; authority, tentative removal, acceptance and rejection are separate actions. Canonical progress corrections, logs, real playback snapshots, manual analysis, confirmed restart and short confirmed audio tests share the existing process ownership. Browsing is silent. `--no-admin-panel` disables it; never expose it with Funnel. See [administration](docs/admin-panel.md).

### Raspberry Pi setup

`scripts/setup-pi.sh` is an idempotent setup script for the actual device: it targets `/dev/sda`, may format it, writes an `/etc/fstab` entry, flashes ReSpeaker XVF3800 firmware if needed, installs system packages, and runs `uv sync`. Verify the device and back up anything on it first.

## Development

```bash
task              # list all tasks
task check         # lint + typecheck + pytest suite + audio smoke test (ask first)
task lint          # ruff check
task fmt           # ruff check --fix && ruff format
task typecheck     # strict app + Passend Lezen/NRC provider modules
task test          # hermetic pytest suite
task test-audio    # list devices, record 3s, play a tone
task record-wake-word -- --label jo_jaapje --speaker <name>
task record-noise -- --category tv
```

Run the real wake model without audio hardware (`task test-wake-word` alone uses a stub):

```bash
uv run pytest -q tests/test_wake_word.py
task test-wake-word -- --detector livekit --model wakeword-training/jo_jaapje.onnx --reference-dir tests/fixtures/wake_word --snr inf
```

The synthetic “Jo Jaapje” clips are positives. The ten real-voice “Jaapje”
clips and TV/radio noise are negatives. These are regression checks, not a
threshold-tuning set or a substitute for [live trials](docs/r1-first-release-plan.md).

With permission, `task record-wake-word -- --speaker user1` records “Jo Jaapje”
under `recordings/jo_jaapje/`. To benchmark those clips instead of the default
synthetic references, use `--reference-dir recordings/jo_jaapje`.

The NRC reader uses `NRC_USERNAME`/`NRC_PASSWORD` and the existing Gemini key for
explicit alternative narration. Set `NRC_DATA_DIR` to private SSD storage in
production. Its JSON/JSONL CLI exposes the standalone provider, not R1 voice tools.
Never commit credentials or authentication state. See [`providers/nrc/README.md`](providers/nrc/README.md).

### Nightly habit learning

The SSD diagnostic profile enables a startup-owned nightly analysis at 03:00
Europe/Amsterdam, independent of Live connections. One late catch-up is allowed;
there are no same-night retries. Existing memory remains readable with
`--no-transcripts`. `--habit-analysis-model` selects the non-Live text model and
`--habit-mission` selects the editable mission. The job sends permitted diagnostic
text and the habit snapshot to Gemini, validates all output, and publishes through
the serialized memory worker. Three consecutive actual failures leave a durable administrator
health alert; healthy low-evidence skips do not clear it. The admin panel's **Missie**
page edits the mission and its Dashboard shows the analysis status/alert and can start a
run ([admin panel](docs/admin-panel.md#mission-and-nightly-analysis-56)). See
[nightly operations and acceptance limits](docs/issue-34-runtime-operations.md#issue-53-supervised-nightly-habit-analysis).

Explicit serialized same-day manual reruns are allowed; scheduled dates remain deduplicated. Healthy skips do not consume evidence dates or erase the failure streak.

## Project structure

```
src/jaapje/
├── agent.py               # JaapjeAgent: Gemini Live session, receive loop, tool dispatch
├── audio.py                # AudioHAL: PyAudio wrapper, mono/stereo + resampling helpers
├── wake_word.py             # Streaming LiveKit WakeWord 2 detector and test stub
├── tools.py                 # ToolRegistry + tool declarations/handlers
├── content_runtime.py       # Process content composition, preferences, jobs and projections
├── content_host.py          # Exclusive focus and generation-fenced start tickets
├── music/                   # Tagged stored-CD catalog, decoder, player and durable plans
├── admin/                   # Admin panel: Dashboard, revision-checked memory editors, mission editor (stdlib HTTP threads)
├── memory/                  # Markdown memory: domains, discovery/readMemory, session context, habit merge, storage worker
├── habit_analysis.py        # Supervised nightly habit analysis (scheduler, window, alert)
├── habit_extraction.py      # Non-Live Gemini extraction: log reconstruction, mission, validated candidates
├── __main__.py               # Entry point (CLI args, .env, signal handling)
└── test_*.py                 # Smoke tests / benchmark harnesses (run directly, see above)

providers/passend_lezen/       # Authenticated source, canonical tools/history, complete artifacts and local reading
providers/nrc/                 # Standalone NRC CLI/library; not registered in R1 voice
wakeword-training/            # jo_jaapje.onnx, trained on the Mac
configs/                      # XVF3800 settings and historical wake training configs
scripts/                       # Pi setup, hardware diagnostics and announcement generation
tests/fixtures/wake_word/      # Synthetic “Jo Jaapje” clips
recordings/                    # “Jaapje” alone and background noise (negative examples)
example_code/                  # Vendored Gemini Live API reference examples (not part of the app)
docs/                          # Spike findings and other engineering notes (see below)
personality.txt                # Dutch system prompt loaded at startup
habit-mission.txt              # Editable mission (English) for nightly habit extraction
```

## Documentation

- **PRD**: [GitHub issue #1](../../issues/1) — problem statement, user stories, hardware/software architecture decisions, shipping phases.
- **Domain glossary**: [`AGENTS.md`](AGENTS.md) and [`docs/agents/domain.md`](docs/agents/domain.md) — core vocabulary and architecture.
- **Spike findings**: `docs/spike-*.md` — dated investigation write-ups behind specific decisions (e.g. the wake word engine evaluation in `docs/spike-7-findings.md`).
- **NRC Provider Binding**: [`providers/nrc/README.md`](providers/nrc/README.md) — its scope, operational model, and CLI.
- **Runtime operations**: [`docs/issue-34-runtime-operations.md`](docs/issue-34-runtime-operations.md) — transcript privacy/storage, health semantics, resource ownership, and real-device evidence.
- **Memory**: [ADR-0001](docs/adr/0001-markdown-memory-substrate.md) (Markdown substrate and the built directory layout), [ADR-0002](docs/adr/0002-rich-logging-over-privacy-minimisation.md) (rich diagnostic logging) and the [memory release acceptance checklist](docs/memory-release-acceptance.md) (automated coverage, measurements and remaining device/live-speech scenarios).
- **Admin panel**: [`docs/admin-panel.md`](docs/admin-panel.md) — tailnet access, editing/monitoring/restart/diagnostics and evidence limits; [ADR-0003](docs/adr/0003-admin-panel-stdlib-thread.md) for the threading model.
- **Issue tracker**: all PRD, spikes, user stories, tasks and bugs live as GitHub issues (`gh issue list`).
