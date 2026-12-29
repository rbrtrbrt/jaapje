# Runtime health, transcripts, and shutdown (#34)

## R1 local activation and outage lifecycle

This section supersedes the older always-connected/reconnect and startup-discard
policies in the dated verification records below. Those records remain historical
component evidence, not qualification of the new wake lifecycle.

1. Process-owned capture publishes 640-sample/40-ms mono16k PCM16 frames locally.
   LiveKit WakeWord 2 scores “Jo Jaapje” in 80-ms steps at threshold `0.80`.
   Inference runs on one daemon worker with an eight-frame queue, never in a
   PortAudio callback. Reset model state on each listener generation change;
   its roughly 12 seconds of context are not the command retention limit.
   Idle/content listening opens no Live session and uploads no microphone PCM.
   A hit with no audible frame in the listener's two-second lookback is ignored
   before pausing content or playing a repeat request. This check uses −40 dBFS
   or the configured speech threshold if lower; it does not change the command
   boundary or impose a cooldown after a conversation.
2. Wake pauses host content before cloud setup and owns the shared activation lock.
   Only one connection opens, with a 15-second setup bound. Repeated/late worker
   detections are generation-fenced. Failure ends the interaction; no reconnect,
   request replay, tool replay or implicit content resume follows.
3. A two-second command ring retains a wake utterance only if its beginning was
   established after 400 ms of local quiet. If there is no normal onset, a
   separate boundary at −36 dBFS (or the configured threshold if lower) can
   retain a quiet command. It requires its own preceding quiet and uses the
   same level for the end of the command. The classifier has
   no word alignment, so retained PCM includes the wake word; this is **not proof
   of exact post-keyword-only isolation**. A current hit with an unknown or evicted start
   discards the original input. After the acknowledgement and a short pause for
   the speaker to finish, “Sorry, wat zei je?” invites one reply without a new
   wake. Only fresh post-prompt audio can reach Live. Three audible 40-ms frames
   within 320 ms open the connection with that short pre-roll; six seconds without
   a reply closes locally with the falling cue. Gaps and expired wakes still
   fail closed. Setup retention is capped at 500 frames (20 seconds,
   640,000 PCM bytes) and never carried into another activation. It stays in RAM
   unless the independent caregiver conversation archive is explicitly enabled;
   then only the validated current utterance is copied into that local archive.
4. The rising cue acknowledges a validated local wake before connection setup.
   Keep speaking. During cue output and its 250-ms tail the two tone frequencies
   are attenuated in the retained microphone audio; no frame is discarded merely
   for overlapping the cue. The 400-ms quiet check gates initial upload, not the
   beep. Missing capture or retention overflow still requests a fresh command.
5. Healthy follow-ups need no wake word. TurnComplete ends only a model turn.
   Live receives Dutch transcription hints and wake vocabulary, not a forced
   transcript. During model speech the sustained gate keeps the configured
   pre-roll. A second path checks for a short fricative followed by a voiced
   burst within 320 ms, with a peak at least −26 dBFS and at least the configured
   threshold. It sends at most 400 ms of pre-roll. Both paths clear playback
   locally. Compare `Lokale onderbreking` with Gemini `Onderbroken` and check
   the actual next answer; one event does not imply the other.
   With resumable content, a wake with no further audible frames gets a local
   Tova question after the normal quiet check. Only fresh speech after the prompt
   is eligible for upload. Silence closes locally after the conversation timeout.
   If there was further sound, the retained utterance goes to Live as usual:
   a transcribed bare wake can still trigger the local offer. A concrete request
   takes precedence. A plain yes can accept only the current, unambiguous offer
   on the next reply. A named choice or direct continuation is also possible.
   Model speech is never consent. Playback waits for closing cue, required
   warnings and successful connection cleanup. A failed start gets local feedback.
   A clear Dutch goodbye in the user's final transcript (for example
   “Dankjewel, tot ziens”) stops further microphone uploads. The host allows a
   brief reply until `end_conversation`, turn end or a three-second deadline,
   then uses the normal foreground-response, audio-drain and closing-cue path.
   If Live omits the transcript final flag, a completed, uninterrupted turn can
   confirm the phrase. Partial transcripts, quoted phrases, model text, plain
   thanks and playback “stop” do not trigger this fallback.
   Semantic end, authorized deferred start, or 30 seconds without user speech
   after physical model drain ends the interaction; queued output and foreground
   handlers prevent timeout, accepted background jobs do not. Function responses,
   allowed model drain, falling cue and SDK cleanup precede content start.
   Required incomplete-selection warnings use bundled host audio and a
   generation-fenced physical render receipt; absent/failed/stale warnings refuse
   the start. Restored connectivity alone never resumes content.
   A failed falling cue marks the activation lost even without operator shutdown,
   so it cannot commit a deferred start. Capture retention faults remain checked
   while network/tool sends are blocked; they end the activation, not wait for I/O.
6. First Internet/requested/active-Live failure starts a non-resetting 120-second
   grace. Failed user activation gets local grace speech; source/memory errors do
   not create a global outage. At cutoff the host pauses/fences all content and
   waits for two seconds of physical output silence before loss speech. Suspended
   wakes open no conversation. Empty recovery probes alone may establish idle
   Live (no mic/cues/tools, 15-second bound, 5-second exponential backoff capped
   at 60 seconds); success restores availability, not the failed interaction.
   Restoration and repeat announcements explicitly say “Jo Jaapje”. Microphone
   frames during announcements are excluded from wake detection. Verify on the
   actual speaker that neither announcement nor its echo activates Jaapje.

HAL owns PyAudio and independent model/local-speech/hi-fi routes. Local speech has
a separate 1 MiB bounded ring; it never counts as model/convergence/transcript
audio. `output_silent_for()` uses nonzero callback output and scheduled DAC timing;
this is device-emission evidence, not proof the user heard anything. Shared
speech/reading gain applies once at final emission; music attenuation is separate.
Diagnostic speech uses per-chunk callback receipts and cancellation clears its
local output, not queued model speech. The process audio lock excludes activation
while diagnostics own output.
SDK cleanup is independently bounded and shielded from repeated caller cancellation;
both client handles still get their release attempt. A failed native hi-fi close
retains stream ownership, fences its source, forbids retry/replacement and prevents
shared PyAudio termination. It is an unsafe process-restart state, not released audio.

Schema 3 records `render_end`: completed only after a completed turn physically
drains, interrupted after local/server cut-off, unknown on unproved completion.
Neither generated transcripts nor a successful tool response establish hearing.
Text without generated audio, muted output and overflow-discarded model samples
cannot establish completed rendering. An interrupted packet's trailing output
transcription cannot reopen the terminated model turn, including when TurnComplete
appears in the same provider message. The narrow music-volume auto-resume guard
requires complete current-turn ASR matching a bounded Dutch volume-only phrase;
mixed questions, incomplete/older/no ASR and other tools forfeit eligibility.
This is an activated-conversation guard, not an offline command recognizer.
No physical audio/Live acceptance was performed for this integration. User-approved
idle/reading/music soak, cue-overlap/endpoint tests, route latency, barge-in, outage
announcement audibility and device-failure trials remain release gates.

## Running and privacy

File transcript persistence is **off by default**. Opt in with a dedicated directory
on the SSD, not the SD card:

```bash
task start -- --input-device XVF3800 --output-device XVF3800 \
  --transcript-dir /mnt/ssd/jaapje/transcripts
```

Omit `--transcript-dir`, or pass `--no-transcripts`, to disable persistence. These
options, and #49's `--diagnostic-log-dir` (see
[SSD diagnostic learning profile](#issue-49-ssd-diagnostic-learning-profile)), are
mutually exclusive. There is no implicit home-directory fallback or environment
variable that silently enables storage. Choosing opt-in is deliberate: Jaapje's
conversations can contain sensitive personal information.

The flags control the JSONL writer only. The existing interactive terminal still
shows user transcription, generated assistant text, and tool results. A supervisor
that saves terminal output can therefore retain conversation contents independently
of transcript settings; configure its access and retention accordingly. Health
snapshots themselves contain no text, PCM, tool arguments/results, credentials, or
exception payloads. Transcripts are records, not agent memory.

### Optional caregiver conversation audio

The [Gesprekken page](admin-panel.md#conversation-recording-and-inspection-117)
can independently enable local SSD audio recording when its storage capability is
configured. Text flags above are not an audio-off switch. Audio begins only for a
new authorized activation; off fences new capture immediately without deleting history.
Processed microphone is captured before the playback gate, including speech suppressed
from Gemini; speech-device samples are captured after gain at actual callback rendering,
including cues. Neither is an acoustic recording of what the person heard.

Recordings use stereo 16-kHz PCM16 WAV on one approximate shared timeline (microphone
left, device output right), bounded producers and a daemon storage writer, never
filesystem I/O in PortAudio callbacks. Callback anchor jitter is reconciled with
sample continuity; missing data, hardware overflow/underflow and queue/storage failures
remain explicit rather than silently claiming a complete conversation. Recording stops
at the interaction handoff, before deferred content; it does not archive ordinary
book/newspaper/music playback or idle room audio. The default 14-day/20-GiB audio policy
is separate from canonical text retention, and recordings are not habit-learning input.

### Canonical text writer storage

The writer creates nested directories as needed, secures the selected directory to
`0700` and matching files to `0600`, and rejects symlink paths, foreign-owned
storage, unsafe parents, and nonregular/multiply-linked matching segments. Use a
dedicated directory: existing matching transcript files have their permissions
secured and may be removed under retention policy. Files outside the profile's
matching `transcript-<32 hex digits>-<8 digits>.jsonl` namespace (`diagnostic-…` for
the #49 profile) are left alone. There is no
application encryption; protect the SSD, account, backups, and any terminal logs.

Default storage limits (`TranscriptConfig` for embedded callers):

| Control | Limit |
| --- | --- |
| Segment size | 10 MiB |
| Total matching segment size | 100 MiB |
| Retention age | 30 days |
| Queued records | 256 |
| One encoded record | 64 KiB, including JSON metadata/newline |

Rotation keeps records whole. Age/total-size pruning runs on startup and writes;
segments are also rescanned on rotation. Retention can remove older portions of a
conversation; this is not an archival database. Oversized records and submissions
to a full queue are rejected, counted, and reflected in health. Records are
best-effort writes, without fsync or a power-loss durability promise. A partial
filesystem write followed by failure can leave a truncated last JSONL line.

Routine conversations retain **no PCM**. `task test-audio` records only in memory;
explicit calibration/echo diagnostic commands have their own artifact policies.
Changing transcript settings neither starts PCM recording nor changes those tools.

## Hardware audio smoke

`task test-audio` records three seconds of PCM in memory and plays two tones.
Silence is valid capture; nobody needs to speak for the check to complete.
The standalone `AudioHAL.record()` uses a callback rather than a blocking read,
collects the requested sample count, and allows the requested duration plus one
second for delivery after opening the stream. Missing or incomplete capture raises
`TimeoutError`; stream cleanup is attempted on both success and failure.

A capture timeout does not repair a stalled USB audio device. If direct ALSA
capture also fails at the XVF3800's native stereo PCM16 / 16 kHz format, first
release other audio clients, then reconnect/power-cycle the device and repeat the
smoke. Rediscover the device by name after reconnection; card numbers can change.
During the 2026-10-19 investigation, direct capture returned `Input/output error`
and ALSA capture pointers stayed at zero despite `RUNNING`; reconnecting restored
capture. Static firmware/AEC preflight passed before reconnection, so passing
configuration checks alone does not establish working audio delivery.

## Transcript interpretation

Each record carries `schema_version`, `run_id`, `session_id`, `turn_id`, monotonic
`sequence` within the run, UTC `timestamp_utc`, `event`, and `actor`. Schema 2
(#49) adds `kind`: `content` records (`text_delta`, `tool_call`, `tool_result`)
always carry `actor: user | agent`; `lifecycle` records (`session_start`,
`session_end`, `turn_end`) carry `actor: null`. Concatenate deltas in sequence
within their identities, rather than sorting by wall-clock timestamp. Input text is
tagged `input_transcription`; assistant text is tagged `generated_not_heard`. The
latter never proves which words reached the speaker.

`tool_call` records hold Gemini's `call_id`, `name`, and generated `arguments`;
`tool_result` records hold `call_id`, `name`, the `result` returned to Gemini, and
`outcome`: `ok`, `error`, `unknown_tool`, or `cancelled` (session teardown before the
result was observed; a handler running in a worker may still have completed). Both
are `actor: agent`, never the user's words, even when arguments paraphrase them.
They keep the identity of the turn that issued them, repeated as
`caused_by_turn_id`: that turn's `input_transcription` deltas are the correlated user
input. Input transcription can arrive after the call, still within that turn. The
link is correlation, not authorization; a turn with no user deltas had no
transcribed input.

`turn_end` records distinguish `completed`, `interrupted`, and `unfinished`.
A disconnect ends an open turn as unfinished before ending the session; fresh wake
opens a new session identity without claiming conversation resumption. Interruption
is terminal and cannot subsequently become completion. A completion carried in an
interrupted provider message is ignored; new input can open a new turn. Late output
following an interruption is ignored until new input or a tool call (which opens a
new turn). Sequence gaps and rejected/
dropped counters mean persistence was incomplete, not that omitted text never
existed. These files are never fed back into the Live model; only the diagnostic
profile is input to nightly habit analysis.

Schema 1 (#34) records stay readable during retention. They lack `kind` and tool
events; their `turn_end` carried `actor: agent` and `text_source`.
`transcript.read_transcripts(directory, profile=, since=, until=)` is the offline
reader for both versions. It reads only regular files in one profile's segment
namespace (default `diagnostic`, the only learning input) and never writes. It
returns `TranscriptEvent`s normalized to schema 2 semantics (the original
`schema_version` is kept; v1 `turn_end` becomes `actor: None`). The time window
applies per turn. A turn whose first event lies in `[since, until)` is returned whole,
including its later events. Otherwise it is omitted, so consecutive windows never
split or duplicate a turn. A turn is also omitted when the record just before its
first event is missing, because its opening words cannot be shown to be complete.
Session records are filtered by their own timestamps. Segments last modified more
than a day before `since` are not opened. Events come per run in sequence order,
runs ordered by their first returned event. Torn, malformed, or unknown-version
lines, including content records with an invalid actor, are counted in
`skipped_lines`, not raised.

## Issue #49: SSD diagnostic learning profile

The deployment that enables learning selects an explicit second profile of the
same writer and ledger. This is not a change to the opt-in default:

```bash
task start -- --input-device XVF3800 --output-device XVF3800 \
  --diagnostic-log-dir /mnt/ssd/jaapje/logs --diagnostic-mount /mnt/ssd
```

| Control | `--transcript-dir` (#34) | `--diagnostic-log-dir` (#49) |
| --- | --- | --- |
| Retention age | 30 days | 365 days |
| Total matching segment size | 100 MiB | 5 GB (5,000,000,000 bytes) |
| Segment size / queue / record | 10 MiB / 256 / 64 KiB | same |
| Mount validation | none | required |
| Learning input | no | yes |

Both profiles write the same schema-2 records, including tool events. The two
diagnostic flags must be given together, and the log directory must lie inside the
mount point; otherwise startup fails with exit status 2 before any hardware access.
Consumers decide eligibility with `TranscriptConfig.learning`, which is true only
for the diagnostic profile.
Retention is per writer directory and profile: the diagnostic profile writes and
prunes only `diagnostic-…jsonl` segments, the opt-in profile only
`transcript-…jsonl`. Pointing one profile at the other's directory therefore
neither prunes nor mixes in the other's records. Use separate directories anyway;
each profile's size cap counts only its own segments. Retention is independent of any content-cache budget:
cache pruning never touches the log, and the log never evicts cache content.

Python cannot infer "SSD" from a path, so the deployment names the mount point.
Before creating anything, the writer walks the configured path by directory
descriptor. It requires that the mount point and its ancestors already exist,
that the mount point is on a different device than its parent (a real
mount), and that every directory below it is on the mount's device. Only below the
mount point are missing directories created. If the SSD is not mounted, the empty
mount-point directory on the SD card is detected and **nothing is written anywhere**:
there is no SD-card fallback. Health shows transcript `state: failed` with
`failure_reason: mount_unavailable` (or `mount_mismatch` for a directory on another
device), and the combined snapshot is degraded. Voice interaction continues; final
flush reports a persistence failure and the process exits nonzero, as for other
writer failures. A bind mount of the same filesystem is not recognized as a mount.
The mount is checked once, when the writer starts: an SSD that mounts after Jaapje
started leaves learning off (`mount_unavailable`) until a restart. Order the service
after the mount, e.g. systemd `RequiresMountsFor=/mnt/ssd`.
If the SSD disappears while running, writes stay on the pinned directory descriptor
and are never redirected to the SD card; I/O errors fail the writer
(`storage_failed`).

Transcript health now includes `profile` (`opt_in` | `diagnostic`) and `learning`.
`learning` is true only for a working diagnostic profile. With `--no-transcripts`
(or no persistence flag) health reports `{"enabled": false, "learning": false}`.
There is no permitted input log, so habit extraction is disabled, while existing
memory stays readable. Queue rejections, oversized/invalid records, and dropped
writes remain visible counters; health and error text never contain paths, record
contents, tool arguments/results, or exception messages.

Privacy stance (ADR-0002): the diagnostic log deliberately is not privacy-minimized.
It records full ASR text, generated responses, and tool arguments/results. The
administrator (the user's son) is its sole reader. What nightly analysis may
*derive* is governed separately by the editable mission prompt. Its transcript text
goes to Gemini, which already processes the speech live. The log lives on the SSD for
SD-card write endurance, not space. Protect the SSD, account, and backups; there is
no application encryption.

## Issue #52: habit extraction inspection

`task test-habit-analysis` is an explicit network harness, **not** part of `task check`.
It warns that selected diagnostic log text **and habit memory** are sent to Gemini.
It prints validated candidates, individual rejection reasons, and the complete
dry-run `merge_habits` result. It never initializes memory, takes a writer lock,
publishes a plan or writes a topic/backup/state file.

```bash
task test-habit-analysis -- \
  --log-dir tests/fixtures/habit_analysis/logs \
  --memory-root tests/fixtures/habit_analysis/memory \
  --since 2026-10-01 --until 2026-10-20 \
  --mission /path/to/habit-mission.txt
```

Supply `GEMINI_API_KEY` via the environment or `.env`. The mission defaults to
`habit-mission.txt` beside `personality.txt`; missing, unreadable and empty files
fail before network activity, with no hardcoded mission fallback. `--since` /
`--until` select whole turns by their opening time (inclusive/exclusive local dates,
Europe/Amsterdam); `--until` also freezes the merge cutoff. `--current-date` is the
run date only, never evidence. The configured non-Live `--model` defaults to
`gemini-3.8-flash`; `--timeout` bounds each call (120 s, no retries, no tools).
`--max-prompt-chars` defaults to 400,000 including immutable instructions, schema,
mission, all six topic texts and protected line IDs/revisions. Whole turns are
packed into chunks; an oversized single turn fails explicitly instead of dropping
evidence. Configure this character budget below the selected model's input limit.
All chunk calls/schema parsing must succeed before any candidate set escapes.
Matching keys pool evidence across chunks only when wording, topic, operation,
target and assessments agree. Compatible NONE reinforcement and UPDATE refinement
on the same target remain separate observations: only the NONE evidence can
increase corroboration. Competing UPDATE wordings or incompatible targets reject
the key. Assessment disagreements reject the key **before** individual semantic
filtering, so a rejected protected conflict cannot disappear behind a later
`unrelated` assessment.

The reusable core is `jaapje.habit_extraction`, outside the storage-only memory
package. The scheduler calls `read_mission(path)` on **every** run, then
`reconstruct_log(read_transcripts(directory, since=..., until=...))`, and
`await extract_habits(client, snapshot, log, mission, current_date, config)`.
`ExtractionFailed(reason)` is a sanitized whole-run failure; `Extraction` contains
`observations`, candidate `rejections`, `chunks` and `rejection_counts()`.
Use those observations with `merge_habits(snapshot, observations, cutoff_date)`,
always the **same snapshot** shown to Gemini. The caller owns/cleans up both
`client.aio.aclose()` and `client.close()`; both closes must be attempted even if
the asynchronous close raises. No retries occur inside extraction.
`EvidenceLog.completed_user_turns` / `source_dates` support scheduler thresholds;
the harness intentionally does not enforce nightly volume thresholds.
`allocate_habit_ids(snapshot, count)` returns fresh `h<N>` identities above both
the snapshot's known IDs and `snapshot.state.id_high_water`. Publication records
the independent monotonic mark as `- id_high_water: N` in operational `habits.md`,
even when deleting a line removes its ID from the current identity mapping.
Existing state without this field derives its initial mark from known IDs.

ASR deltas are joined by ledger run/session/turn identity in sequence order.
Citations identify the first user delta (`<run_id>.<sequence>`) and dates derive
from its source-local timestamp, not the model. Interrupted, unfinished and
sequence-damaged turns are context only. Assistant text is `generated_not_heard`;
generated arguments and tool results are never user evidence or proof of playback.
Each turn in the prompt carries `observation_date`, `local_time` (Europe/Amsterdam
`HH:MM` of its first user input, so daily rhythms can be inferred) and
`follows_heard_reply`; the model still supplies no timestamps. A user answer (e.g.
`ja`/`nee`) to a suggestion in the previous turn of the same session is evidence when
cited in both `evidence_event_ids` and `prompted_evidence_event_ids`; Python rejects
the candidate (`unheard_prompt`) unless that turn has `follows_heard_reply`: the
previous turn completed (not interrupted) with assistant output and no sequence hole
lies between the two. The
schema also requires `sensitive`, `inferred` and `derived_from_line_ids` (habit ids
or `<topic>@<revision>:<line>` of any nonblank line; unknown → `unknown_line`); a
sensitive, inferred or `???`-derived candidate (or a challenger of a `???` line)
becomes a `???` proposal. The flags are
the model's best-effort judgement; only `???` inheritance is
enforced. Merge: an ADD starts `~~~` (hidden) and goes live at three distinct dates
of which at least one has unprompted evidence (dates resting only on prompted
answers are kept in `prompted=`; re-citing a recorded event never changes that);
challengers need the same; a `~~~` line without evidence for 60 days before the
cutoff is deleted, its key floored and its pending challengers become `~~~` lines.
Tool result **bodies are explicitly omitted** (outcome/name remain); articles
returned by tools are not user utterances. The #49 reader's aggregate
`skipped_lines` flags malformed/unknown-version/torn input; sequence holes exclude
affected turns. `TranscriptLog.sequence_gaps` retains window-relevant breaks
detected before filtering, and `damaged_turns` counts turns excluded for missing
opening predecessors. Reconstruction carries these diagnostics into `EvidenceLog`
alongside retained damaged turns; excluded evidence does not erase loss reports.
The reader does not distinguish malformed categories. No lost text is guessed.
It materializes a window before the core streams turns into bounded prompts;
this reuses #49's safe segment/window semantics.

`tests/fixtures/habit_analysis/` is entirely synthetic Dutch data:
schema-2 `logs/diagnostic-…jsonl` spans October 11, 14 and 18 with 21 completed
user turns plus interrupted turns. `memory/habits/` supplies Trouw at breakfast,
an authoritative no-radio-after-20:00 line, rejected button use, and rejected
calling Wim after lunch with a known key. The log includes Trouw→NRC transitions,
Mulisch after dinner, back-15-second requests, assistant-only jazz suggestions,
generated Volkskrant arguments, interrupted Telegraaf input, a button-use
paraphrase, a changed-key duplicate of calling Wim, and a possible cross-topic
contradiction of the authoritative radio line. `response.json` is a recorded-shape
fake response for hermetic tests, including forbidden evidence and invented
counts/dates which must never enter memory. No real personal data or key is present.
Inspect real output for omitted useful habits and incorrectly `unrelated`
paraphrases/contradictions. Semantic recognition remains best-effort; new keys do
not make it reliable. Deterministic marked-byte/identity/exact-text protection is
separate from that limitation.

Live synthetic inspection (2026-10-20, `gemini-3.8-flash`, draft #32 mission):
21 completed user turns / three dates / one chunk produced **3 validated,
0 rejected, 0 merge-rejected** candidates: back-15-second requests, Mulisch
after dinner, and UPDATE of breakfast Trouw to Trouw→NRC. The dry run would
change `bediening`, `boeken`, `kranten`; `published: false`. The UPDATE preserved
the old count/date (1x, 2026-10-01), as specified; the ADDs pooled three dates.
The rejected button paraphrase, changed-key phone duplicate and cross-topic
evening-radio contradiction did **not** appear in the output, nor did jazz,
generated Volkskrant arguments or interrupted Telegraaf. This absence is
encouraging, not proof the model recognized every semantic conflict rather than
merely omitting it. There was no obvious missing unprotected sample habit.
Mission tuning should inspect whether preserving the transition's condition
“after Trouw is finished” is better than the shorter returned “daarna NRC”.

Review-fix verification (2026-10-20): lint and strict typecheck passed; the focused
extraction/harness/transcript/merge/habit suite passed **224 tests**. A throwaway
real-filesystem extraction→merge→publication→deletion→floor-publication→restart
run allocated `h1`, then `h2`, persisted `id_high_water: 2`, and offered `h3` next.
Its damaged input reported one sequence gap and one excluded turn while retaining
20 complete user turns. A separate real-Gemini harness run with the current #32
mission and copied synthetic fixtures failed with `extraction_error:ServerError`.
This was a provider failure, not a successful semantic evaluation; no retry was
made, and every temporary input/memory file remained byte-identical.


## Issue #53: supervised nightly habit analysis

Startup owns one `HabitAnalysis.serve()` task independently of Live reconnects.
Only the diagnostic SSD profile enables learning; opt-out and the ordinary
30-day transcript profile leave existing memory reads enabled. At 03:00
Europe/Amsterdam the runner claims the current local date durably. A late
restart runs one current-date catch-up, never one call per missed night.
An attempt (including failure or healthy skip) consumes that date; there are no
same-night automatic retries. A manual run before 03:00 also consumes that date.
An admission the storage worker refuses before writing (an unsettled write, a
full queue, or a deadline before the write started) is a non-durable `busy`
outcome: the date is not consumed, analysis stays available and the timer
re-admits at its next minute check.
`--habit-analysis-model` / `JAAPJE_HABIT_ANALYSIS_MODEL` selects the non-Live
model (default `gemini-3.8-flash`); `--habit-mission` /
`JAAPJE_HABIT_MISSION` selects the mission, read afresh on every run.

The exclusive source cutoff is the local midnight immediately preceding the
run, frozen even if extraction crosses another midnight. Interpretation uses
a rolling 28 local dates plus uncovered dates after failures: back to
`covered_cutoff`, the cutoff of the last healthy run (success or skip), or
before any healthy run to the first failed window. Admission records the
window, so failures before the habits read still extend the next one. The
window is bounded by diagnostic retention and the whole-domain reset
floor. Per-topic/key reset floors remain enforced in validation/merge; all reset
generations and all six topic revisions are revalidated at publication.
Retention clipping, skipped lines, sequence gaps and excluded damaged turns
remain administrator diagnostics, not evidence. Fewer than 10 distinct completed
user turns or fewer than three source dates yields healthy
`skipped_insufficient_evidence`; no accepted candidates and no expired tentative
line yields healthy `skipped_no_eligible_candidates` (expiring a `~~~` line alone
still publishes). These skips preserve the failure streak and
last failure reason. Candidate rejection/markers are not run failures.

The runner uses the same `HabitSnapshot` for extraction, validation, merge and
publication. All chunks must validate before any publication. Durable
`habit-analysis.md` in the configured operational state directory is separate
from `habits.md` (identity/replay/reset state). It stores attempt/success/
covered cutoffs, window start, observed reset generation, failure streak/category,
publication results and rejection/loss counts. An admitted interrupted attempt
counts once and is not retried on same-date restart. Corrupt scheduler state,
a storage refusal or an uncertain state write disables further analysis rather
than inventing success. Three completed failures (the running attempt does not
count yet; an interrupted one does) set a persistent `habit_analysis.alert` and
degrade runtime health; only actual success clears it. Nothing is spoken to the
user.

Administrator integration must marshal onto the application event loop.
`request_run()` immediately returns `started`, `busy`, `already_attempted`,
`disabled`, `stopped` or `unavailable`; the runner owns and supervises the
resulting manual task. `snapshot()` immediately exposes running and durable
sanitized status. `await trigger()` is the same serialized runner for direct
administrator scripts/tests. `initialize()` precedes either entry point.
Shutdown first calls `request_shutdown()` (closing publication admission),
then awaits `close()`: analysis is cancelled and both text-client handles are
independently closed with bounded cleanup. Already-started native writes may
settle; unsettled publication is reported uncertain, never described as absent,
and `MemoryWorker` prevents racing writers until it settles.

The admin panel (#56) is that integration: its Dashboard button calls `request_run()` on
the loop and renders `snapshot()`, and its mission editor writes the runner's configured
mission path ([admin panel](admin-panel.md#mission-and-nightly-analysis-56)).

**Acceptance limit:** automated fixtures and copied synthetic logs are not real
user-log validation. No real personal log or memory is read or changed by this
ticket's smoke. Real-log threshold usefulness, Dutch ASR/semantic quality,
caregiver inspection and live spoken recall/write/reconnect remain human
acceptance: select permitted real SSD logs, inspect the #32 mission's proposals
and rejection categories, and confirm the next Live connection recalls only
active permitted habits. Provider errors are failed runs, not semantic passes.
Hardware/audio `task check` is reserved for the integration owner, serially.

Administrator-triggered API smoke (2026-10-20) used a temporary copy of the
21-completed-turn, three-date synthetic diagnostic fixture, copied fixture
memory, the current reviewed #32 mission copied from the integration checkout,
and the configured real Gemini key loaded only inside the throwaway process.
`request_run()` returned `started`; the actual runner completed with **failed /
`extraction_provider_error`**, streak 1, no published/failed/uncertain topics,
and no success cutoff. No retry was made. The sanitized runner deliberately
does not retain the raw provider message/class; this is evidence of the
administrator/extraction/failure-persistence path, **not** a successful Gemini
semantic or real-log acceptance. All writes were confined to temporary memory
and operational state; real memory, real logs and hardware were untouched.


## Health and recovery

`[Health]` log messages contain structured JSON approximately every 30 seconds and
once after core cleanup and transcript flush. `final: true` identifies the latter.
Snapshots include:

- Connection state and lifetime session/reconnect/failure counters.
- Capture publications, delivery, queue high-water/drop counts, age, staleness, and
  inactive/stalled stream state. Drops are counted at publication even if no later
  chunk is delivered. Stale delivery means over 120 ms; capture stall means over
  one second without capture, or an unexpectedly inactive stream.
  The sender separately identifies authorized initial-utterance retention:
  `counters.capture_retained` counts those delivered frames. Their deliberate wait
  for connection/readiness still contributes to raw `capture_delivery_age_ms` and
  `capture_max_age_ms`, but does not create an age-only `stale_capture` fault.
  Ordinary live input keeps the 120-ms fault threshold; capture gaps, overflow and
  invalid retention are not excused by this distinction.
- Playback queue duration, overflow bytes/incidents, confirmed mid-turn starvation,
  native callback status flags, and stream ownership/activity.
- Transcript queue/write/rejection/flush status and console loss/failure status.
- Cleanup failure counters and sanitized fault categories.

Expected silence, initial prebuffering, completed-turn padding, closed capture
between sessions, and PortAudio output priming are not faults. Starvation is only
confirmed when more model audio arrives after a pending mid-turn gap, avoiding a
false underrun at normal completion. Counters last for the process lifetime;
transient runtime/audio fault indicators recover after 60 seconds without another
incident. A persistent writer failure, console failure/loss, or currently stale/
stalled capture keeps the combined snapshot degraded. Health is operational
instrumentation, not an acoustic quality verdict or proof of prompt audible barge-in.

Persistence and console producers never wait for filesystem/terminal I/O. A full or
failed sink is visible in snapshots while voice interaction continues. If the
terminal itself is blocked, no terminal report can be guaranteed observable;
restoring it may reveal queued reports, and shutdown failure is also reflected in
the process exit status.

## Issue #38: playback prebuffer

`--playback-prebuffer-ms` is an integer duration with a default of **800 ms**.
`--playback-prebuffer-ms 0` disables waiting for the playback threshold; there is
no additional environment variable. Startup logs the selected policy. Negative,
noninteger, or over-capacity values produce a configuration error before audio
hardware initialization, hardware preflight, or provider access.

This is **model-output** buffering, not `--gate-preroll-ms`, which retains
**captured input** so Gemini can hear speech preceding gate confirmation. The
gate's calibrated -26 dBFS / 600 ms window / 280 ms active / 800 ms captured
pre-roll remains unchanged. Matching 800 ms defaults do not couple these controls.

The existing playback ring holds the audio; there is no second queue or timer.
The duration rounds **up** to complete PCM frames in the actual hardware playback
buffer format, after model-audio resampling and before stereo duplication. The
rounded byte threshold must fit the existing **50,000,000-byte** capacity. At the
normal mono 16 kHz PCM16 format, 800 ms is 12,800 frames / 25,600 bytes.
The existing discard-oldest overflow policy is unchanged; deliberate pacing and
backpressure remain issue #41.

Playback waits for the threshold initially and again after confirmed mid-turn
starvation. More audio arriving after a pending mid-turn gap confirms starvation
and increments the existing underrun counter once; the subsequent restart wait
does not create extra underruns. Turn completion releases a shorter buffered
reply immediately, and session/shutdown draining also releases such audio.
Interruption or local barge-in clears waiting PCM immediately, resets the next
burst's prebuffer state, and does not wait for the threshold or a timeout.

Prebuffer silence, normal completed-turn padding, and idle callbacks are not
physical model playback or new health faults. Only model PCM actually handed to
PortAudio advances playback activity, its existing acoustic tail, and AEC warm-up.
Clearing a queue does not erase the tail of PCM already emitted; queued-but-unheard
audio does not create or extend that tail. Queue duration can therefore be nonzero
while playback is intentionally silent.

Hardware-free verification (2026-10-19) exercised the real HAL, resampler, ring,
and duplex callbacks with only PortAudio creation replaced: a 40 ms queued
fragment emitted silence with capture marked inactive; completion released it on
the next callback. Clearing buffered audio and restarting capture did not replay
old PCM. A resumed mid-turn gap incremented starvation exactly once and buffered
again; short completion released that restart. Both owned streams closed exactly
once. CLI probes rejected negative, fractional, and over-capacity durations with
exit status 2. These checks establish state/ordering behavior, not audible quality.

A larger threshold adds initial/restart latency in exchange for a larger reserve
against uneven delivery. Zero minimizes that added latency but provides no such
reserve. Actual recording/playback or network conversations require explicit
immediate operator approval.

### Supervised comparison (2026-10-19)

After explicit approval, `task check` passed (Ruff, strict Pyright, **305 pytest
tests**, and the real 3-second recording/tone smoke). The operator compared 0 ms
and 800 ms on the XVF3800 with `gemini-3.8-live` / `google-genai` 2.18.0, using the
unchanged speech gate. A throwaway probe wrapped the real runtime and measured
HAL enqueue entry to the first output callback containing that reply's PCM.
It retained no conversation PCM and enabled no transcript files.

| Reply | 0 ms policy: enqueue to first callback | 800 ms policy: enqueue to first callback |
| --- | ---: | ---: |
| Initial short color reply | 15.9 ms | 371.4 ms |
| Story start | 34.6 ms | 207.7 ms |
| Reply after interruption | 73.4 ms | 148.9 ms |
| Short reply after reconnect | 31.5 ms | 134.7 ms |

These are four individual observations per policy, not controlled repeated
measurements: generated replies differed. Timing includes resampling, threshold
accumulation, and callback scheduling; it excludes the wait before model PCM
reaches the HAL and does not measure DAC/acoustic latency. An 800 ms audio reserve
does not necessarily impose 800 ms wall-clock delay when generation is faster
than playback. This trial establishes **no measured jitter improvement**.

The operator reported clean short/long replies and genuine barge-in at 0 ms, and
a clean reply without stale audio after an induced normal receive completion
exercised real session cleanup/reconnect. At 800 ms the short reply and story
start were fine, but the operator reported roughly **15 seconds before hearing
the answer after “Stop, noem twee kleuren.”** The eventual reply's HAL-to-callback
delay was only 148.9 ms; the longer delay preceded that boundary. Existing logs
do not isolate input-turn detection versus provider response timing. This is an
unresolved observed limit, **not a clean barge-in latency acceptance** or proof
that the prebuffer caused the delay.

Later the 800 ms session encountered `ConnectionClosedError`, 548 dropped capture
chunks, and a maximum delivered capture age of about 316 ms. It reconnected
automatically; the operator confirmed a clean new reply with no old audio.
Transient health recovered. Both runs ended with zero playback underruns,
overflows, native callback status incidents, or cleanup failures; both capture
and playback streams closed, both processes exited 0, and final health was
healthy. The 0 ms run had no capture drops or session failures. The 800 ms
connection/capture incident and response delay remain recorded risks; this small
trial does not establish durable smoothness or fix issue #36.

### Delay follow-up (2026-10-19)

A second approved 800 ms session tried to reproduce the long post-interruption
wait. A throwaway text-only probe timed capture, gate, send, provider-event, and
playback boundaries. No PCM was retained, and the probe and logs were deleted.
None of the trials reproduced the wait:

| Interruption timing | Operator | Speech end → reply output (probe) |
| --- | --- | ---: |
| Just after a story ended | under 2 s | ~1.3 s |
| During the story's last sentence (gate opened) | under 2 s | ~1.1 s |
| Overlapping the final word of “Tel tot dertig” | under 2 s | ~1.0 s |

Findings for the next investigation:

- Gemini sent `generation_complete` seconds before the end of local playback, but
  `turn_complete` arrived at about the moment local playback ended. Speech during
  playback therefore reaches a provider turn that is still open and is treated as
  an interruption.
- While playback is active and the gate is closed, the sender transmits silence
  in place of captured audio. In the overlap trial the gate never opened, so the
  start of the phrase was lost: Gemini transcribed only “twee kleuren”. It still
  replied promptly. The original slow case had the same pattern (a
  provider-initiated interruption with no gate confirmation), so this is the
  leading suspect if the wait recurs.

If it recurs, note when speech started relative to the end of playback.

## Ownership and shutdown

- `__main__` owns final audio shutdown, health reporting, transcript persistence,
  console output, and the SIGINT/SIGTERM handlers.
- Each activation owns its sender/receiver/tool/clock tasks, session context, and
  both async and synchronous SDK client handles. Both close independently:
  SDK `Client.close()` does not close `Client.aio`.
- Capture owns the shared duplex stream for the process. SDK cleanup discards only
  activation-scoped conversational output; it does not stop process capture or
  an authorized content start. Final stop retains #33's callback-bound bridge and
  fail-closed teardown contract.
- Cleanup attempts independent stages after a failure. An original runtime failure
  remains primary, with cleanup failures chained. Unsafe stream stop/close is not
  retried; PortAudio termination is withheld when callback quiescence is uncertain.

SIGINT and SIGTERM request the same coordinated stop, including local listening
or connection setup. Task cancellation waits at most two seconds. Native
cleanup waits at most two seconds (playback drain has a three-second allowance),
async session/client cleanup stages at most four seconds, and final audio cleanup
has a seven-second outer allowance. Transcript and console closing each wait at
most two seconds. These are per-stage bounds, not one global shutdown deadline.
Repeated audio shutdown awaits the same cleanup result rather than closing again.

Live connections and empty recovery probes allow two seconds for the WebSocket
close handshake. A silent peer can therefore be disconnected locally before
the activation's four-second session guard expires. A failed cleanup still
prevents deferred playback and triggers shutdown. Look for `Cleanup failed:`
in the journal for the stage and error type; the log omits exception text.

Native/terminal/filesystem calls run on daemon threads, not the default asyncio
executor. Python cannot safely kill a blocked native call: a timed-out thread may
remain until process exit. A timed-out stream close forbids another audio close or
reuse racing that thread; session/client cleanup still proceeds. This is a fail-
closed process-restart condition, not a claim that a wedged driver was repaired.

Expected operator shutdown exits 0. Startup failures, unsafe audio teardown, other
fatal runtime failures, and failed final sink flush/close exit nonzero. Provider
session errors and GoAway end the current activation without reconnect/resumption.
Outage probes recover availability only and upload no microphone audio.
Persistence failure does not stop an active voice
session but is reported at shutdown as a failed persistence/flush result.

## Prototype inspiration and deliberate omissions

The sibling checkout was a source of operational contracts, not copied source.
The new modules are implemented independently around Jaapje's existing callers.

| Prototype idea | Jaapje implementation/decision |
| --- | --- |
| Structured health and lifetime counters | `health.py` plus observations at `AudioHAL`'s existing capture/playback seams; `JaapjeAgent.health_snapshot()` combines sinks and audio. |
| Bounded asynchronous transcript persistence | `transcript.py`: a private directory-fd-based JSONL writer and a separate session/turn event ledger; opt-in instead of the prototype's default-on policy. |
| Cleanup ownership and primary-error preservation | `lifecycle.py` bounded operations; per-session orchestration remains in `agent.py`; final ownership remains in `__main__.py`. |
| Nonblocking console and output-last shutdown | `console.py` bounded daemon writer handles both logging and interactive output; final console close follows core cleanup. |
| Prototype application and GoAway exit | Omitted. No second runtime, no `app.py` replacement, no exit-on-GoAway adoption. |
| Release qualification framework and broader decoder diagnostics | Omitted. No wholesale release gates, unknown-payload logging, resumption, or acoustic qualification claim. |

Personality, tool registry/declarations, provider packages, hardware preflight,
calibration, USB capture-health tooling, and AEC/gate constants remain unchanged.
Wake-word wiring, memory, NRC voice integration, and audible barge-in tuning (#36)
are outside this change.

## Verification — 2026-10-17

`task check` passed: Ruff, strict Pyright, **228 pytest tests**, and the real-device
AudioHAL smoke. The latter recorded 96,256 bytes in 3.02 seconds and completed tone
playback. One pre-existing Google SDK `_UnionGenericAlias` deprecation warning was
reported. Standard ALSA/JACK enumeration warnings did not prevent audio operation.
`uv run python -m jaapje --help` exposed the opt-in/disable controls.

Fault regressions exercise publication-time capture drops, stale/inactive capture,
callback faults, expected padding/prebuffering, starvation confirmation, independent
cleanup failures, original-exception preservation, real-process SIGINT/SIGTERM,
blocked/full/failing sinks, continued microphone delivery under blocked persistence,
secure storage, rotation/retention, turn interruption, and reconnect identities.
The hardware-free runtime integration drives actual `AudioHAL`, agent event/tool
handling and transcript persistence with simulated PortAudio/provider endpoints.

The user explicitly approved recording/playback and temporary text persistence,
then separately gave a go-ahead immediately before live checks. Supervised Gemini
run: shared XVF3800 input/output, user-reported distance **50 cm**, firmware 2.0.9,
pinned host preflight passed, unchanged gate **-26 dBFS / 600 ms / 280 ms / 800 ms**.
Speaker gain/room noise were not measured in this run.

- Before reconnect: **2/2 ordinary requests** heard and answered cleanly; user let
  both replies finish without speaking and reported both OK.
- One real `get_time` tool invocation completed.
- A throwaway runner ended receive once, exercising normal session cleanup and a
  new Gemini connection; it did not simulate a provider-issued GoAway. After
  reconnect, **1/1 ordinary request** was heard and answered cleanly.
- **1 genuine barge-in attempt**: the new request was understood, but the user
  reported that old speech continued. The logged gate opening (320 ms) and
  interruption event are not an audible-interruption pass. This reproduces the
  separately tracked #36 limitation; it was not tuned or hidden here.
- SIGTERM shut down normally, exit **0**, approximately 0.11 seconds from receive
  exit to final health output. Both streams reported closed; final health healthy;
  no capture drops, playback underruns/overflows, callback status faults, sink
  rejections/failures, or cleanup failures. Maximum capture delivery age was about
  69.4 ms. There were two sessions and one reconnect.
- Private persisted output: **74 ordered records**, two session starts/ends, five
  distinct turns (**4 completed, 1 interrupted**), tagged input/generated sources;
  directory `0700`, file `0600`, one 22,826-byte JSONL segment, no PCM files. All
  74 accepted records were written and the writer reported closed. Unfinished-turn
  behavior was verified by deterministic tests, not claimed from this completed
  live sample.
- Temporary SSD transcript directory and throwaway runner were deleted after
  metadata/state inspection; conversation contents were omitted from tool logs.

This is a short functional smoke, not production/acoustic qualification. Issue #34
was closed at the maintainer's request: the remaining audible barge-in overlap is
tracked separately in #36 and is not a blocker for #34. Closure does not mean the
audible-interruption criterion passed.

## Issue #36: capture/gate duration correction

The production capture default is now **640 samples at 16 kHz = 40 ms** per
callback. Previously it was 1,024 samples = 64 ms, although the sender passed each
callback directly to a gate that counted it as 40 ms. Seven sustained active
chunks therefore contained 448 ms while reporting 280 ms. Historical gate logs
from that configuration understate PCM duration; they never measured acoustic
stopping latency.

The correction uses compatible capture sizing, not a new reframing buffer or
threshold tuning. ASR remains XVF3800 channel 1, PCM16 at 16 kHz; stereo playback
still supplies the left-channel hardware AEC reference. The bounded eight-chunk
capture bridge and session ownership/cleanup paths are unchanged. Its maximum
retained PCM duration is now 320 ms rather than 512 ms. The gate's unchanged
defaults now correspond to actual audio:

| Gate quantity | Frames | PCM duration |
| --- | ---: | ---: |
| One input frame | 1 | 40 ms |
| Minimum active audio | 7 | 280 ms |
| Sliding window | 15 | 600 ms |
| Maximum retained pre-roll | 20 | 800 ms |

Gate-enabled capture rejects incompatible sample rate, channel count, sample
width, or configured buffer duration before opening the microphone. The gate also
rejects unexpectedly sized callback PCM rather than silently miscounting it.
`--no-barge-in-gate` retains the unfiltered capture path.

The deterministic regression in `tests/test_audio.py` crosses the actual duplex
callback, channel extraction, bounded bridge, `receive_capture()`, sender, and gate,
with production audio/gate configuration. It checks sustained activity, both sides
of the sliding-window boundary, complete ordered pre-roll (including the 800 ms
bound), and no duplicate speech after opening. A restart regression verifies that
pending activity/pre-roll cannot leak across sessions and ordinary speech still
flows after the acoustic tail expires.

Hardware-free verification of the duration correction: Ruff and strict Pyright
passed, and the full pytest suite passed with the #33/#34 lifecycle regressions.
One existing Google SDK deprecation warning remains. A runtime smoke drove the
real HAL/sender/gate through simulated PortAudio: 640 samples/frame, gate opening
after 280 ms of sustained active PCM, and 280 ms of ordered released speech.

### Local yield on gate confirmation

Opening the gate now clears queued playback in `_audio_sender()` **before** the
first network send of pre-roll, instead of waiting for Gemini's `Interrupted`.
Model audio that arrives afterwards for the same provider turn is discarded until
that turn's terminal event (`Interrupted` or `TurnComplete`). If the provider turn
had already completed and only queued audio remained, nothing is suppressed; the
next reply plays normally. Turn state resets when capture starts, so it cannot leak
across reconnects. The thresholds are unchanged.

`tests/test_audio.py::test_local_barge_in_yields_before_network_and_preserves_next_reply`
drives the real duplex callback, sender, gate, and receiver. In-flight old audio,
already-completed turns, and reconnects are each covered, with blocked pre-roll
sending. It checks for silence on the next callback, ordered pre-roll, and playback
of the following reply.

### Supervised trials — 2026-10-18

Setup: shared XVF3800 input/output, speaking distance 50 cm, speaker gain
unchanged, XVF3800 PCM mixer 100% / 0 dB, firmware 2.0.9, pinned host preflight
passed, gate -26 dBFS / 600 ms / 280 ms / 800 ms, 640-sample capture. A temporary
in-memory probe recorded numeric milestones only (no PCM or text files).

| Attempt | Build | User verdict | Gate → queue clear | Gate → `Interrupted` | Gate → silent callback |
| --- | --- | --- | ---: | ---: | ---: |
| 1 | Duration fix only | Talked over instruction; answered colours | 375.8 ms | 375.3 ms | 398 ms |
| 2 | + local yield | Still talked over instruction | <1 ms | 322 ms | 38 ms |

In attempt 1, the gate reported 600 ms of PCM and 23.9 s of story audio was
queued at clearing. In attempt 2, the gate reported 280 ms and 14.1 s was queued.
PortAudio estimated a further ~40 ms from callback to DAC; that is a scheduling
estimate, not an acoustic measurement.

Attempt 2 was also recorded on a phone. Its audio was aligned with the probe's
per-callback speaker output by envelope correlation (r = 0.97, 10 ms resolution).
That alignment maps each callback to the moment *its audio was heard*: callback
time + output latency. Probe events placed on the phone timeline therefore carry
the device output latency, which is not measured separately. User speech was
identified as phone energy exceeding the speaker prediction
(phone ≈ speaker − 4.3 dB; 90th-percentile prediction error 6.8 dB):

| Milestone | Phone time | From speech onset |
| --- | ---: | ---: |
| User says “Stop” (acoustic onset, phone) | 44.20 s | 0 |
| “Stop” loud in ASR channel (+ input **and** output latency) | ~44.52–44.64 s | ~0.32–0.44 s |
| “Stop” rejected (5 frames ≥ -26 dBFS = 200 ms < 280 ms) | — | — |
| “noem twee kleuren” loud in ASR (same shift) | ~45.20 s | ~1.0 s |
| Gate confirms (callback time + output latency) | 45.45 s | 1.25 s |
| Speaker audibly silent (acoustic, phone) | 45.48 s | **~1.28 s** |

The end-to-end figure is acoustic at both ends: onset and silence are both phone
observations. The intermediate rows are not wall-clock times: each carries the
device round trip, which the loopback test below puts at about 140 ms.

#### Device latency by loopback (2026-10-19)

A throwaway probe played a windowed chirp, six repeats per configuration, on a
full-duplex callback stream shaped like `AudioHAL`'s (PCM16, 2 ch, 16 kHz,
640-frame buffers). It located each chirp in the capture by cross-correlation.
Output and input of one callback share the device sample clock, so each loop
delay is sample-exact. The XVF3800's right capture channel was temporarily
re-routed to internal taps (`AUDIO_MGR_OP_R`, baseline `7 3`), restored
afterwards, and verified by the normal preflight. No audio was persisted.

| Loop (capture channel 1) | Delay | Spread (6 repeats) |
| --- | ---: | ---: |
| Far-end raw tap (host + USB only; no acoustics) | 82.8 ms | 0.5 ms |
| AEC reference tap (far end + gain + `AUDIO_MGR_SYS_DELAY` 12) | 83.5 ms | 0.5 ms |
| Raw mic 0 (adds DAC, speaker, air, mic ADC) | 85.8 ms | 0.5 ms |
| **ASR channel (production; adds beamformer/AEC/NS)** | **140.4 ms** | 8.4 ms |

PortAudio reported 40 ms input and 40 ms output stream latency (ALSA buffering at
the 640-frame/40 ms period). That accounts for 80 of the 82.8 ms electronic loop.
The device taps give the remaining components directly:

| Direction | Components | Total |
| --- | --- | ---: |
| **Output** (playback cleared → sound stops) | host buffer 40 ms (PortAudio-reported) + USB/DAC/speaker/air ≈ 3 ms | **≈ 43 ms** |
| **Input** (user speaks → ASR frame reaches the gate) | mic ADC ≈ 0–3 ms + XVF3800 ASR processing ≈ 55 ms + USB + host buffer 40 ms (PortAudio-reported) | **≈ 97 ms** |

Only the 40/40 host split relies on PortAudio's report. Every other figure, and
the 140 ms round-trip total, is measured. The channel-0 conference output was not
usable for timing: its correlation peaks varied by up to 0.8 s between repeats.

Consequences for the 1.28 s overlap:

- About 0.10 s is input latency before the gate can see speech at all.
- About 0.04 s is output latency after the playback queue is cleared.
- About 1.1 s is the gate's duration rule: the short “Stop” was rejected, and the
  gate opened only on the following phrase.

The phone-based ~0.3 s round-trip estimate was an overestimate; it compared
loudness peaks, not onsets.

The remaining overlap therefore comes mainly from detection: the duration rule
rejects a short interjection. “Stop” peaked
at -10.5 dBFS in the ASR channel. Speaker-only ASR
residual in the same session peaked at -25.1 dBFS (p99 -28.2) over 308 frames
(~12 s), with no frame at or above -22 dBFS. Lowering `--gate-min-active-ms` to
200 or 240 ms would also open on the repository's recorded 400 ms false-resume
burst.

**Decision (maintainer, 2026-10-18): keep the current gate.** One candidate was a
second, high-confidence opening path: three consecutive frames at or above
-20 dBFS. It would have opened about 0.8 s earlier in attempt 2 and still rejected
the recorded false-resume burst. It was not adopted, because the evidence is a
single trial with a one-frame margin and about 12 s of echo sampling. Any future
gate change should first be profiled with longer `aec_probe.py
gate-profile`/`gate-compare` echo and speech runs at the deployed volume.

**Known limit:** with the current gate, a short spoken interjection is not
confirmed. Jaapje yields once the interruption contains about 280 ms of sustained
loud speech within 600 ms, about 1.3 s after onset in the measured trial.
Audible acceptance (prompt yielding) was **not** achieved. The issue's repeated
interruption/uninterrupted-reply acceptance trials were not run after this
decision: two genuine interruptions were recorded, and no uninterrupted-reply
trial was run on the final build.

## Issue #37: live AEC convergence

Static preflight checks the pinned host binary, firmware, and DSP configuration.
It does **not** establish that the running echo filter has converged.
`__main__._run_monitored_session()` owns one `AECConvergenceMonitor` for the voice
runtime, outside activation/Live ownership. A fresh activation is not a hardware
reset: cumulative emitted-audio accounting and the monitor survive it.

Both model playback callbacks report `PlaybackRender.emitted_model_bytes` with the
mono hardware playback format, after resampling and before any stereo duplication.
Queued audio, padding, interrupted/overflow-discarded backlog, and general-purpose
tone playback do not advance warm-up. This measures model PCM handed to PortAudio
for rendering, not acoustic quality or word-level proof of audibility.

The existing read-only policy is unchanged: no query before **five cumulative
seconds** of emitted model audio, then one query per newly available whole emitted
second, through **15 cumulative seconds**. Silence and short replies can leave the
monitor pending indefinitely without failure; this is not a startup or wall-clock
deadline. No pre-speech convergence requirement is imposed. Control reads run in a
worker, retain the five-second command timeout and serialized command pacing, and
never write/reset DSP settings.

Health snapshots include `aec_convergence.state`: `not_started`, `monitoring`,
`converged`, or `failed`, with `emitted_seconds` sampled at the state transition
(`null` before monitoring starts). Success/failure also emits an immediate health
snapshot, so a short run need not wait for periodic reporting. Success retires the
monitor task without interrupting ordinary voice interaction. A failed hardware
read or false convergence through the emitted-audio deadline sets the persistent
failed health state and `aec_convergence_failure`, logs the existing remediation,
clears playback, requests coordinated shutdown, and exits nonzero. It is not a
Gemini fault and is never retried by the provider reconnect loop.

The runtime gives normal session cleanup a bounded 25-second allowance before
bounded task cancellation; independent final audio/sink cleanup still follows.
The existing per-stage cleanup limits remain in force. Shutdown before warm-up
leaves state `monitoring`, not `converged` and not a convergence failure. A
successful chip convergence flag is not full acoustic qualification and does not
change the known #36 short-interjection limit.

### Verification — 2026-10-19

`task check` passed: Ruff, strict Pyright (**0 errors/warnings**), **269 pytest
tests**, and the real-device AudioHAL smoke (**96,000 bytes in 3.01 seconds**, tone
playback completed). One existing Google SDK `_UnionGenericAlias` deprecation
warning remains. ALSA/JACK enumeration warnings did not prevent audio operation.
Separate explicit go-aheads preceded the audio check and live Gemini trial.

The hardware-free runtime reproduction used actual entrypoint ownership and HAL
callbacks: six rendered model seconds produced zero convergence queries before
the fix, then exactly one query and `converged` health afterwards. Integrated
regressions in `tests/test_convergence_runtime.py` exercise real agent decoding,
HAL rendering, monitor, and host adapter with simulated device/provider endpoints:
warm-up versus queue/padding/silence, continued voice interaction after success,
pending monitor ownership across GoAway and fresh capture delivery, false results
through 15 emitted seconds, malformed/failed/timed-out reads, independent cleanup
failures, control-read isolation from capture, cancellation/races, and nonzero CLI
exit. Playback regressions cover both output modes, 24-to-16 kHz resampling,
partial padding, interrupted/overflow-discarded backlog, and non-model output.

Supervised real-device trial, about **5.5 minutes**:

- Shared XVF3800 input/output, firmware **2.0.9**, pinned host revision
  `e4c2073e1470180746580a6ba5468c9bf45026e1`; static preflight passed.
  Gate remained **-26 dBFS / 600 ms / 280 ms / 800 ms**, 40 ms capture.
- Initial silence left convergence `monitoring`, with healthy capture and no
  wall-time convergence failure. Actual model playback subsequently produced
  `converged` at **5.040 cumulative emitted seconds**, with an immediate healthy
  structured report while the rest of the reply remained queued.
- The user reported **2/2 ordinary replies completed normally** before reconnect,
  including a `get_time` invocation after convergence.
- An in-memory throwaway receive wrapper ended receive once, exercising normal
  session cleanup, the existing reconnect backoff, and fresh capture. This was
  controlled receive completion, not a real provider-issued GoAway. Convergence
  health retained the original **5.040-second** result. The user reported **1/1
  normal audible answer** after reconnect.
- SIGTERM stopped the process with exit **0**. Final health: `stopped`, `healthy`,
  convergence `converged`, both streams closed, **2 sessions / 1 reconnect**.
  No capture drops/gaps, playback underruns/overflows, callback-status faults,
  sink loss/failure, or cleanup failures were reported. Maximum delivered capture
  age was approximately **118.4 ms**. Receive exit to final health took about
  **0.14 seconds**.
- Transcript persistence stayed disabled; no PCM/transcript files or runner script
  were created. Normal terminal output contained conversation text.

Live failure/timeout injection and reconnect during incomplete warm-up were not
performed on hardware; those paths are covered by deterministic integrated
regressions. Distance, room noise, and speaker gain were not measured. This is a
functional smoke, not acoustic qualification or a new #36 audible-barge-in trial.

## Issue #39: listening cues

Every listening interval is bracketed by two-note cues (-12 dBFS peak, 10 ms
ramps per note, speaker/system gain unchanged):

| Cue | Notes | When |
| --- | --- | --- |
| Opening (rising) | 660 Hz → 880 Hz, 100 ms each | On a validated local wake, before Gemini setup. No pause required. |
| Closing (falling) | 880 Hz → 660 Hz, 100 ms each | When the interaction ends, including setup failure or operator stop after acknowledgement. |

The beep confirms detection, not connectivity. A stop during the opening cue
plays no closing cue. Neither cue proves AEC convergence: the #37 monitor still
waits for emitted model audio.

Order within `JaapjeAgent._connection()`:

1. Local capture already owns the stream; wake pauses content.
2. The rising cue renders through the selected speech output/AEC reference.
3. Capture continues through the cue and Live setup. Overlapping frames keep
   their place in the command, with the two notes attenuated.
4. After initial quiet and successful setup the sender forwards the retained
   utterance without playback-gate erasure.
5. On exit, required responses and allowed model drain precede the falling cue.
   Both SDK handles close; required fixed warnings render; only then may the host
   release a deferred content start. Capture continues locally until process stop.

Cue callback consumption is not acoustic proof. Filtering also attenuates
speech at the two note frequencies and cannot remove arbitrary room echo.
Verify intelligibility, including during the 250-ms tail, on the deployed route.

Cues bypass model storage/accounting and create no transcript or convergence
credit. Health reports completed opening/closing cues and pending cue state.
The retained `cue_capture_discarded` counter stays zero for the new tagged route;
actual bridge overflow is still a capture drop, not an intentional discard.

The session owns each wait; `CUE_TIMEOUT_SECONDS` (2 s) bounds it. An opening
cue timeout or failed output records `opening_cue_failure`, releases the
session's resources through normal cleanup, and exits nonzero rather than
reusing suspect audio. A closing cue failure records `closing_cue_failure` and
cleanup continues; it is not a resource-release failure. Operator stop or
cancellation ends an opening-cue wait immediately; a capture/output stream
stopped by another path fails it. Cue state is reset on every exit, so no partial
cue or captured audio crosses into the next connection. Fatal audio failures
(capture start, opening cue, sender) request shutdown after cleanup, so the stop
waiter cannot cancel cleanup and report them as an operator stop.

A stop while the model is still speaking first drains queued playback (up to the
existing drain bound) and then plays the falling cue; the cue does not cut off
the reply. A second Ctrl+C requests the same stop and does not skip the cue.

### Verification — 2026-10-19

`task check` passed: Ruff, strict Pyright (**0 errors/warnings**), **319 pytest
tests**, and the real-device AudioHAL smoke (**96,000 bytes in 3.01 s**, tone
played). `tests/test_cues.py` drives real HAL callbacks, agent connection
ownership, and the convergence monitor with simulated device/provider endpoints:

- note direction of both cues;
- exact L/R rendering of both cues in both output modes;
- exact fresh post-cue PCM, with startup and cue-era capture discarded;
- no gap/drop/underrun/warm-up accounting from cues;
- tail gating of a cue-echo burst versus unclipped immediate speech;
- rising → capture → falling on the old stream before it closes, per reconnect,
  and falling on operator stop;
- refusal before capture, cancellation, and a cross-thread stream stop;
- a stalled opening cue (fatal, released, nonzero) and a silent closing cue
  (fault only, released);
- operator stop mid-opening-cue (no closing cue);
- real-process SIGINT and SIGTERM through the entrypoint's signal handlers: the
  falling cue is rendered before the stream closes, and the process exits 0.

The stalled-output test first reproduced the stop race: with shutdown requested
before cleanup, the failure was swallowed and the runtime returned normally.

Supervised real-device trial after explicit go-ahead, about **1.5 minutes**:

- Setup: shared XVF3800 input/output, firmware **2.0.9**, host revision
  `e4c2073e1470180746580a6ba5468c9bf45026e1`, gate
  **-26 dBFS / 600 / 280 / 800 ms**, `gemini-3.8-live`, transcripts disabled.
- A throwaway in-memory wrapper ended receive once after 60 s to force a
  reconnect. This was not a provider GoAway.
- The user heard all four two-note cues with the intended direction: rising at
  start, falling then rising at reconnect, and falling after SIGINT.
- Each opening cue completed about **240 ms** after capture start. The closing
  cue was logged about **200 ms** after receive ended. Each cue discarded **6**
  frames.
- The user asked "Hoe laat is het?" after the first rising cue and "Waar ligt
  Riga?" after the second. Both answers were prompt, correct, and clear.
- Gemini's input transcription read "What's it?" and "Daar ligt Riga." Those are
  transcript inaccuracies, not misunderstood requests.
- No user turn appeared without speech.
- SIGINT exited **0**, with the falling cue before capture stopped. Final health:
  `stopped`, `healthy`, **2 sessions / 1 reconnect**, `opening_cues` **2**,
  `closing_cues` **2**, and no faults. It also reported zero capture
  drops/delivery gaps, underruns, callback-status events, and cleanup failures.

No audio or transcript files were written. Cue-timeout and output-failure paths
were not injected on hardware; they are covered by the deterministic tests.
Speech starting inside the 250 ms tail was not exercised on hardware. Distance,
room noise, and speaker gain were not measured. This is a functional smoke, not
acoustic qualification.
