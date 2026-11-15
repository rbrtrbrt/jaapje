# Jaapje

Voice-first AI assistant device for a visually impaired user, built on a Raspberry Pi 4.

Jaapje is a custom hardware device — a Pi in a lasercut plywood enclosure with a speaker, USB microphone array, tactile buttons, and a repurposed Android phone — that lets a 92-year-old, practically blind user listen to audiobooks and newspapers, make phone calls, stream radio, and chat, entirely by voice. No screen, no menus. The full problem statement, user stories, and architecture decisions live in the PRD: **[GitHub issue #1](../../issues/1)**.

## Status

This repo is early-stage. What exists today:

- A working voice loop: wake-word detection (standalone, see below) and a live, bidirectional Gemini conversation with tool-calling, built and testable on a regular dev machine (Mac/Linux), no Pi required.
- Ten tools: the seven NRC edition-reading tools plus `get_news` (NOS/NRC/Trouw RSS headlines), `get_time`, and `get_weather` (currently a stub — always replies that weather isn't available yet).
- A custom-trained Dutch wake word model ("Jaapje"), benchmarked on real Pi 4 hardware. See [`docs/spike-7-findings.md`](docs/spike-7-findings.md).
- An integrated NRC edition reader, rebuilt from scratch: authenticated dated editions/articles, validated local MP3/PDF downloads, explicit Gemini 3.8 TTS narration, interruptible HAL playback, queues, bookmarks and local history. See the [provider interface, setup and verification](providers/nrc/README.md).
- Structured runtime health, opt-in private JSONL transcripts (or the SSD diagnostic profile that feeds habit learning), and bounded SIGINT/SIGTERM/resource cleanup. See [runtime operations and verification](docs/issue-34-runtime-operations.md).
- Agent memory (spec #31) as hand-editable Markdown, one directory per domain, with pinned files seeded into every Gemini connection and everything else listed in a filename index and read on demand with `readMemory`. See "Memory" below.
  - Preferences (#43): "Trouw wil ik altijd op 80% snelheid" or "praat wat korter" is stored by `setPreference`/`setPersonality` and applies in every new connection.
  - People (#45, #46): "het nummer van Wim is 06 12345678" is stored by `setPersonFact` in one file per person, found by full name, nickname or relationship; ambiguous names are asked about, never guessed. Name changes rename the file safely.
  - Notes (#47): "Onthoud dat de tandarts morgen belt" becomes a pinned, numbered note with a real date (`addNote`); "vergeet dat" removes exactly that note (`removeNote`).
  - Book and newspaper progress (#48): `updateBookProgress` keeps one record per book and `setNewspaperProgress` notes read articles per edition, and every connection gets one-line summaries of the current book and today's paper. Nothing produces these calls automatically yet (no playback or scraping).
  - Habit learning (#49–#53, #32): a supervised nightly job reads the SSD diagnostic log, asks Gemini for candidate habits under an editable mission, and merges them deterministically into six fixed topic files. Real-Gemini extraction has worked on synthetic fixtures, but the full runs triggered so far ended in Gemini provider errors, and no run on real user logs has been observed yet.
- An admin panel (#54–#56) over Tailscale: Dashboard (runtime health, nightly-analysis status/alert, manual run), raw Memory/Preferences editors, authoritative/rejected line markers, safe pins/person renames, confirmed record/domain resets and the mission editor. See "Admin panel" below.

Not yet implemented: wiring the wake-word detector into the main run loop (today `jaapje` connects straight to Gemini Live on startup rather than waiting for the wake word), Passend Lezen (audiobooks), phone calls, radio, applying a stored playback speed, the PRD's remaining admin screens (Logs, System, Terminal, Audio), and the hardware integrations (buttons, rotary knob, XVF3800/PCM2704 audio routing). These map to PRD phases 1–4 and the open spike/enhancement issues on the [issue tracker](../../issues). The memory system's live-speech and on-device release scenarios are still open; see the [memory release acceptance checklist](docs/memory-release-acceptance.md).

## Tech stack

- **Python 3.14**, single-process production runtime — no TypeScript, no Bun, no separate services. Vendored examples may contain other languages.
- [`google-genai`](https://pypi.org/project/google-genai/) 2.x for the Gemini Live API (`gemini-3.8-live` by default), bidirectional audio + tool calling over one WebSocket session.
- `pyaudio` for audio I/O, `livekit-wakeword` (ONNX, conv-attention) for local wake word detection.
- `httpx` for RSS/Gemini narration, `curl-cffi` plus `selectolax` for authenticated NRC sources, and `jsonschema` for the canonical NRC tool contract. Local article media needs `ffmpeg`/`ffprobe`; PDF validation needs Poppler's `pdfinfo`.
- `uv` for dependency management, `ruff` for lint/format, `pyright` (strict mode) for type checking, [Task](https://taskfile.dev) as the command runner.
- Target deployment: Raspberry Pi 4, remote-managed over Tailscale.

## Getting started

Requires Python 3.14, [`uv`](https://docs.astral.sh/uv/), and [`task`](https://taskfile.dev). A microphone and speaker are enough to run locally — Pi-specific hardware (ReSpeaker XVF3800, PCM2704 DAC, Android phone) is only needed for the full device build described in the PRD.

```bash
task setup                      # uv sync --dev
cp .env.example .env            # then fill in GEMINI_API_KEY
task start                      # or: task start -- --input-device XVF3800
```

On first run, `jaapje` prints available audio devices — pass `--input-device`/`--output-device` (an index, or a name fragment like `XVF3800`) if the wrong mic/speaker is picked by default. Prefer the name: ALSA device indices shift across a USB re-plug.

`--model` selects the Gemini Live model, overriding `JAAPJE_GEMINI_MODEL` in the environment or `.env`. Unset uses `gemini-3.8-live`. Startup logs the selected model and installed SDK version; rejected model/access/configuration stops with an error, never a fallback. Tools explicitly use blocking execution on both models.

```bash
# Default Gemini 3.8
task start -- --input-device XVF3800 --output-device XVF3800
# Explicit rollback to the previous model, overriding .env
task start -- --model gemini-3.1-flash-live-preview --input-device XVF3800 --output-device XVF3800
```

The [Gemini 3.8 spike findings](docs/spike-35-gemini-38-findings.md) record SDK/access compatibility, pricing, real-device comparisons, and limits. Gemini 3.8 became the default by explicit operator decision after the trial. Both models overflowed playback storage during long replies, and 3.8 misstated a returned time in one trial. These remain evaluation concerns; the default change does not establish production qualification.

Capture is session-scoped: when a Gemini session ends, Jaapje closes the capture stream and opens a fresh one for the next session. With the same selected input/output device, capture owns one shared full-duplex stream; shutdown drains queued playback before closing it. Stream teardown errors are surfaced and audio reuse is blocked until the process restarts, rather than replacing state that a callback might still use. See [issue #33's lifecycle research and verification](docs/issue-33-stream-lifecycle-research.md).

Playback storage preallocates **50 MB (50,000,000 bytes)** of RAM per `AudioHAL`, storing mono 16 kHz PCM16—about 26 minutes of queued audio. Stereo duplication happens only at hardware rendering. This replaces the trial's 30-second bound; overflow still discards the oldest queued audio. The deliberate pacing/backpressure/overflow policy remains [issue #41](../../issues/41).

Model playback uses `--playback-prebuffer-ms 800` by default, independently of the speech gate's **captured-input** pre-roll. It waits for that much queued model PCM before starting or restarting after confirmed mid-turn starvation; a completed short reply is released without reaching the threshold. Use `--playback-prebuffer-ms 0` to disable this wait. Larger values trade initial/restart latency for more tolerance of uneven delivery; this is not a measured jitter-improvement claim. Durations round up to whole hardware PCM frames and must fit the existing 50 MB buffer; invalid settings fail before hardware/network access. Prebuffer silence is not an underrun or physical playback activity, and interruption clears waiting audio immediately. Overflow policy and gate calibration are unchanged. See [playback policy and supervised comparison](docs/issue-34-runtime-operations.md#issue-38-playback-prebuffer), including an unresolved long wait for the answer after interruption in the 800 ms trial.

Static XVF3800 preflight validates configuration, not filter convergence. The runtime separately monitors convergence after actual model playback and keeps that accounting across reconnects; failure stops the process with remediation. See [live AEC convergence](docs/issue-34-runtime-operations.md#issue-37-live-aec-convergence).

Jaapje marks every listening interval audibly. A rising two-note beep (660→880 Hz, 200 ms) plays each time a Gemini connection is ready, including after a reconnect, and only then does microphone audio start flowing; speak after it. A falling two-note beep (880→660 Hz) plays when listening ends for any reason: reconnect, error, or Ctrl+C/SIGTERM (after any reply still queued has finished playing). Sound picked up before or during a beep is discarded. Speech right after the rising beep is held behind the speech gate for the beep's 250 ms echo tail and released if it is sustained. The beeps say whether Jaapje is listening, not that echo cancellation has converged. A rising beep that cannot be played within 2 s stops the process; a missing falling beep is reported as a health fault. See [listening cues](docs/issue-34-runtime-operations.md#issue-39-listening-cues).

Capture buffers now contain 640 samples at 16 kHz (40 ms), matching the speech gate's calibrated frame duration. The gate retains the unchanged -26 dBFS / 600 ms window / 280 ms active / 800 ms pre-roll defaults. When the gate confirms speech during playback, Jaapje clears its playback queue locally instead of waiting for Gemini's interruption event. Its confirmation log reports captured PCM duration, **not** speech-onset-to-speaker-silence latency. **Known limit:** a short interjection such as “Stop” is too brief for the gate. In the measured trial, Jaapje stopped about 1.3 s after speech began. See [timing correction and trial results](docs/issue-34-runtime-operations.md#issue-36-capturegate-duration-correction) and [issue #36](../../issues/36).

Text persistence is off by default. To enable it on the SSD, add `--transcript-dir /mnt/ssd/jaapje/transcripts`; the learning deployment instead uses the SSD diagnostic profile `--diagnostic-log-dir /mnt/ssd/jaapje/logs --diagnostic-mount /mnt/ssd` (12 months/5 GB, nothing written if the SSD is not mounted). `--no-transcripts` explicitly keeps persistence and learning disabled. Interactive terminal output still contains conversation text. See [privacy, retention, health reports, shutdown, and the known audible barge-in limit](docs/issue-34-runtime-operations.md) before deploying under a supervisor.

### Memory

```
memory/                                     # --memory-root; Markdown on the SD card
├── people/_Willem Janssen_Wim_(zoon).md    # one person per file (setPersonFact)
├── books/De avonden_Gerard Reve.md         # one book per file (updateBookProgress)
├── preferences/_defaults.md, _kranten.md … # fixed topics (setPreference/setPersonality)
├── notes/_12 Tandarts.md                   # one note per file (addNote/removeNote)
├── habits/_dagritme.md, kranten.md …       # fixed topics, nightly job only (+ .bak)
├── person-attributes.md                    # attribute vocabulary (setPersonFact)
├── newspapers.md                           # read articles, last 7 days (setNewspaperProgress)
└── .state/                                 # --memory-state-dir: bookkeeping, not memory
```

A leading `_` pins a file. There are no single all-people or all-habits memory files and no generic memory-writing tool.

`--memory-root` (then `JAAPJE_MEMORY_ROOT`, default the repo's gitignored `memory/`) selects the Markdown memory directory. Startup creates the domain directories, empty preference/habit topic files and `person-attributes.md`, without overwriting anything. Explicit preferences live in `memory/preferences/` (`_defaults.md` for personality and default newspaper, `_kranten.md`/`_boeken.md` for speeds); a leading `_` loads the file into every session. Shipped defaults (gezellig, Trouw) are never written there. Edit these files by hand; a line starting `- !!!` is protected from voice changes and `- xxx` marks a rejected value. Changes apply at the next connection.

Every session also gets a filename index of all records under `people/ books/ preferences/ notes/ habits/`, including unpinned ones (marked "op aanvraag"), plus the attribute names from `person-attributes.md`. Removing the leading `_` keeps a file out of the initial context; Jaapje then reads it on demand with `readMemory`, which returns exactly one indexed record and refuses anything else (dotfiles, `.bak`/`~` backups, subdirectories, symlinks, paths outside these directories). Unpinning `preferences/_defaults.md` makes Jaapje read it before its first answer instead of seeding the settings, trading first-response latency for a smaller prompt.

Memory domains share one filename-escape convention: only the domain's reserved characters are decoded, so unrelated percent text in caregiver-created names stays literal. Calendar dates use `Europe/Amsterdam` regardless of the machine's timezone; stored timestamps remain UTC.

Observed habits live in six fixed topic files in `memory/habits/` (`kranten`, `boeken`, `radio`, `telefoon`, and the pinned `_dagritme.md` and `_bediening.md`), one single-line bullet per habit, e.g. `- Leest 's ochtends de krant. _(8x, laatst 2026-07-30)_`. Only the nightly analysis job (see "Nightly habit learning" below) writes them; Jaapje cannot. A caregiver may write or edit lines by hand: put `!!!` after the bullet to mark a line as authoritative (Jaapje then always sees it), or `xxx` to reject it (it stays in the file but never reaches Jaapje; delete the three characters to restore it). The nightly job adds two sigils of its own, and Jaapje uses neither line: `???` is a proposal waiting for you (sensitive subjects such as health, inferred habits such as a daily rhythm from conversation times, and anything built on another `???` line); delete `???` to accept it or replace it with `xxx` to reject it. `~~~` marks a new habit that is still tentative: the job removes `~~~` once the habit was seen on three different days (at least one not merely a "ja"/"nee" answer to Jaapje's own suggestion), and removes the whole line if it gets no new evidence for 60 days; delete `~~~` yourself to accept it early. A marker covers only its own line. Markers also work after nested tokens such as `> - !!!`, can be combined in any order, and `xxx` wins over everything; `???` and `~~~` hide a line even next to `!!!`. Lines whose `<!-- habit:… -->` comment is not `state=active` (a candidate not yet confirmed, or a replaced habit) are hidden unless marked `!!!`. A deleted topic file is recreated empty at startup; keeping both `dagritme.md` and `_dagritme.md` is reported as a conflict.

People live in `memory/people/`, one file per person named `[_]Full name[_Alias…][_(relationship)].md`, e.g. `_Willem Janssen_Wim_(zoon).md`; facts (`- phone: +31612345678`) stay inside the file, never in the name. A literal `%`, `_`, `(` or `)` in a name is written as `%25`, `%5F`, `%28`, `%29`. `setPersonFact` validates `phone` and `birthday`, accepts any other attribute as text and appends unknown attribute names to `person-attributes.md` with a provisional description for you to refine or merge by hand. A new full name or relationship, or an extra nickname, renames the file and updates the matching `- full_name:`/`- relationship:`/`- aliases:` line, keeping the leading `_`; it never overwrites another file. You may also rename a file (or add/remove the leading `_` to pin/unpin it) by hand; Jaapje sees the new name on its next lookup or connection. If you rename a person's file, update those lines too: while the file name and the lines disagree, Jaapje refuses to change that person and reports it, rather than renaming it back.

Notes live one per file as `memory/notes/_<number> <topic>.md` with `id`, `created_at` (the UTC time the request was spoken) and `text` fields, pinned so Jaapje can mention them when relevant in a conversation you start. It is instructed not to announce them unprompted, and there are no timed reminders. `vandaag`, `morgen`, `overmorgen` and `over N dagen` are written as ISO dates (Europe/Amsterdam, from when you spoke); a bare weekday such as "vrijdag", or other date wording, makes Jaapje ask which date you mean (the tool result tells it today's date and the next such weekday). Note numbers are reserved in `notes.md` in the operational-state directory, `--memory-state-dir` (then `JAAPJE_MEMORY_STATE_DIR`, default `memory/.state`). That directory is not memory and is never shown to the model; it may not be a memory domain directory. Numbers are never reused, even after removal or deleting `notes/`. If `notes.md` is damaged, new notes are refused and memory health turns `degraded` (a conflict) until you repair it; deleting it lets the numbers of already-removed notes come back. Removing a note you edited with `!!!` is refused. Unpin or delete note files by hand as needed.

Book progress lives in `memory/books/<titel>_<schrijver>.md` (one file per book; `_` and `%` in a title or author are written as `%5F`/`%25`) with `chapter`, `position_seconds` (within the chapter) and `last_played_at` (UTC, from when the user spoke). A title or author that differs, such as another edition, is a different book; duplicate files for one book are reported, never merged. `memory/newspapers.md` lists read article IDs under `## <krant> <JJJJ-MM-DD>` headings; each write drops editions older than seven Amsterdam calendar days. Both are summarised in every session whether or not the book files are pinned: the book with the latest `last_played_at` (several at the same moment are listed, not chosen between) and today's editions. Only these fields are loaded, not the rest of a book file.

The nightly job merges new observations deterministically: one observation day counts once however often it is replayed, a new habit starts tentative (`~~~`), a contradicting habit is added as a hidden candidate that replaces the old line only after three separate days (both lines stay in the file; again at least one day must not be only answers to Jaapje's suggestions), and `!!!`/`xxx` lines are never changed. Before replacing a topic it saves the exact previous text as `<topic>.md.bak` (never read back as memory), and it publishes nothing if any habit file changed since it read them. Deleting a learned line (or the job expiring a tentative one) keeps it from being relearned from the same old conversations; that bookkeeping lives in `habits.md` in the operational-state directory (default `memory/.state`), not among your memory files.

`habit-mission.txt`, next to `personality.txt`, supplies editable English scope guidance for habit extraction (quoted user utterances and example candidate texts stay Dutch; candidate text is always written in Dutch). It starts broad across the six fixed topics, preserves conditions and names, proposes the patterns it sees (new habits stay tentative until corroborated), allows sensitive and inferred conclusions only as flagged `???` proposals, and counts heard `ja`/`nee` answers to Jaapje's suggestions. Whether a candidate is sensitive or inferred is the model's best-effort judgement; only `???` inherited from a cited `???` line is enforced by code. The code—not this file—owns the evidence rules, schema, permissions and merge thresholds; changing the mission cannot grant new write access.

Every application write holds `memory/.lock` (`flock`). Take it while editing so a voice change cannot interleave, e.g. `flock memory/.lock nano memory/preferences/_defaults.md`; voice writes then report that the memory is busy. An editor that ignores the lock cannot be made transactional: its edit is detected only if it saves before a write's final revision check, and a later save can overwrite a voice change made in between.

Jaapje records each rename it makes in `renames.md` in the operational-state directory (default `memory/.state`, see notes above) before touching the files and clears it afterwards. After a crash or power loss, the next start (or write) finishes or undoes the rename, so a person is never duplicated or lost. If both the old and the new file exist and one was edited by hand in the middle of a rename, Jaapje cannot tell which version is right: it keeps the note, refuses to change anything in that directory (and to rename anything) and reports a health conflict. Then keep the correct file, delete the other one and delete `renames.md`. Renames and pin changes need a memory directory on a filesystem with hard links (e.g. ext4, as on the Pi's SD card); on FAT/exFAT they are refused and nothing changes.

### Admin panel

Jaapje serves its admin panel on its Tailscale address, `http://<pi-tailscale-ip>:8080/`: a Dashboard with live runtime health, the nightly-analysis status and the number of `???` proposals waiting (with links to their habit files) and `~~~` tentative habits, unfiltered Memory/Preferences editors and the **Missie** (mission) editor. Script-free HTML forms save with revision checks, mark changed lines `!!!` (not when you only delete `???`/`~~~` or replace `???` by `xxx`), accept `???`/`~~~` lines, reject/restore `xxx`, pin/unpin, safely rename people and confirm resets (habit reset floors prevent old evidence from immediately resurrecting conclusions). All writes go through `MemoryWorker` under the shared application lock, never a generic model write tool; cross-site POSTs are refused. There is no password (PRD R7): it binds only to `--admin-interface` (`JAAPJE_ADMIN_INTERFACE`, default `tailscale0`) on `--admin-port` (`JAAPJE_ADMIN_PORT`, default `8080`) and does not start if that interface is down; voice keeps working. `--no-admin-panel` turns it off. Never expose the port with `tailscale funnel`. See [admin panel](docs/admin-panel.md).

### Raspberry Pi setup

`scripts/setup-pi.sh` is an idempotent setup script for the actual device: it targets `/dev/sda`, may format it, writes an `/etc/fstab` entry, flashes ReSpeaker XVF3800 firmware if needed, installs system packages, and runs `uv sync`. Verify the device and back up anything on it first.

## Development

```bash
task              # list all tasks
task check         # lint + typecheck + pytest suite + audio smoke test — run before committing
task lint          # ruff check
task fmt           # ruff check --fix && ruff format
task typecheck     # pyright (strict mode, app + NRC provider module)
task test          # hermetic pytest suite
task test-audio    # list devices, record 3s, play a tone
task test-wake-word
task record-wake-word -- --label jaapje --speaker <name>
task record-noise -- --category tv
```

The cached detector harness is available directly:

```bash
uv run python -m jaapje.test_wake_word benchmark          # accuracy/latency benchmark (stub detector by default)
uv run python -m jaapje.test_wake_word record --label jaapje --speaker <name>
uv run python -m jaapje.test_wake_word record-noise --category tv
uv run python -m jaapje.test_wake_word_cached              # parity + latency tests for the cached detector
```

The NRC reader uses `NRC_USERNAME`/`NRC_PASSWORD` and the existing Gemini key for
explicit alternative narration. Set `NRC_DATA_DIR` to private SSD storage in
production. Its JSON/JSONL CLI and seven registered voice tools share one provider.
Never commit credentials or authentication state. See [`providers/nrc/README.md`](providers/nrc/README.md).

### Nightly habit learning

The SSD diagnostic profile enables a startup-owned nightly analysis at 03:00
Europe/Amsterdam, independent of Live reconnects. One late catch-up is allowed;
there are no same-night retries. Existing memory remains readable with
`--no-transcripts`. `--habit-analysis-model` selects the non-Live text model and
`--habit-mission` selects the editable mission. The job sends permitted diagnostic
text and the habit snapshot to Gemini, validates all output, and publishes through
the serialized memory worker. Three failed nights leave a durable administrator
health alert; healthy low-evidence skips do not clear it. The admin panel's **Missie**
page edits the mission and its Dashboard shows the analysis status/alert and can start a
run ([admin panel](docs/admin-panel.md#mission-and-nightly-analysis-56)). See
[nightly operations and acceptance limits](docs/issue-34-runtime-operations.md#issue-53-supervised-nightly-habit-analysis).

## Project structure

```
src/jaapje/
├── agent.py               # JaapjeAgent: Gemini Live session, receive loop, tool dispatch
├── audio.py                # AudioHAL: PyAudio wrapper, mono/stereo + resampling helpers
├── wake_word.py             # WakeWordDetector implementations (stub, LiveKit, cached LiveKit)
├── tools.py                 # ToolRegistry + tool declarations/handlers
├── admin/                   # Admin panel: Dashboard, revision-checked memory editors, mission editor (stdlib HTTP threads)
├── memory/                  # Markdown memory: domains, discovery/readMemory, session context, habit merge, storage worker
├── habit_analysis.py        # Supervised nightly habit analysis (scheduler, window, alert)
├── habit_extraction.py      # Non-Live Gemini extraction: log reconstruction, mission, validated candidates
├── __main__.py               # Entry point (CLI args, .env, signal handling)
└── test_*.py                 # Smoke tests / benchmark harnesses (run directly, see above)

providers/nrc/                 # NRC source/media/player/state modules, seven voice tools, CLI and tests
wakeword-training/            # Trained ONNX wake word model + pinned mel front-end + eval artifacts
configs/                      # livekit-wakeword training configs
scripts/                       # Pi setup, wake word profiling, mel-pinning utility
recordings/                    # Real-voice wake word clips + noise samples used for benchmarking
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
- **Admin panel**: [`docs/admin-panel.md`](docs/admin-panel.md) — Tailscale access, bind configuration, the R7 boundary and device verification; [ADR-0003](docs/adr/0003-admin-panel-stdlib-thread.md) for the threading model.
- **Issue tracker**: all PRD, spikes, user stories, tasks and bugs live as GitHub issues (`gh issue list`).
