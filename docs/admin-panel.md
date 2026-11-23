# Admin panel (#88–#92)

A same-process tailnet panel: Dashboard, actual host/player/conversation/outage snapshots,
bounded application Logs, raw Memory/Preferences and Mission editors, confirmed Service
restart and explicit Audio diagnostics. No terminal, deployment or arbitrary path/command
controls. Architecture: [ADR-0003](adr/0003-admin-panel-stdlib-thread.md).

## Reaching it over Tailscale

On a tailnet device, open `http://<pi-tailscale-ip>:8080/` (`tailscale ip -4` on the Pi
prints the address) or `http://<pi-hostname>:8080/` with MagicDNS. The panel answers only
requests whose `Host` is the bound address, the Pi's short host name or
`<host>.<tailnet>.ts.net`; anything else gets `403`. If the Tailscale machine name differs
from the Pi's host name, use the IP. The Dashboard refreshes itself every 10 seconds.

## Bind configuration

| Setting | Default | Meaning |
|---|---|---|
| `--admin-interface` / `JAAPJE_ADMIN_INTERFACE` | `tailscale0` | The panel binds this interface's IPv4 address only. |
| `--admin-port` / `JAAPJE_ADMIN_PORT` | `8080` | TCP port. |
| `--no-admin-panel` | off | Do not serve the panel (health shows `admin_panel.state: disabled`). |

There is no address setting and never a wildcard bind. If the interface is absent or has no
IPv4 address (Tailscale down or not yet up), or the port is taken, the panel does not start:
voice keeps working, the startup log says `[Beheer] Paneel niet gestart (...)`, and health
shows `admin_panel: {state: failed, reason: interface_unavailable | bind_failed}` with an overall
`degraded` state. The panel never retries, so start Jaapje after Tailscale is up, or restart
it. For a local check without Tailscale, `--admin-interface lo` serves on `127.0.0.1`
(reach it from elsewhere with `ssh -L 8080:127.0.0.1:8080 <pi>`).

## Security boundary (PRD R7)

Tailscale is the only boundary: the panel has no password or TLS, and memory is not
encrypted at rest. So it must never be reachable outside the tailnet:

- Binding only to `tailscale0` keeps it off the LAN and the USB-tethered phone network.
- Do not publish the port with `tailscale funnel` (public internet); `tailscale serve` is
  unnecessary. A tailnet ACL can further restrict port 8080 to the administrator's devices.
- The `Host` check stops a web page in the administrator's browser from reading the panel
  through DNS rebinding. It does **not** protect writes: a form POST from any website carries
  a valid `Host`. So every request goes through one gate (`_network.admit`) before routing,
  and any method other than GET/HEAD must also carry `Sec-Fetch-Site: same-origin` or an
  `Origin` naming the panel itself, else `403`. Request bodies are capped at 4 MiB (`413`).
  Forms use ordinary POSTs; no JavaScript is needed or permitted by the CSP.
- Secrets are never shown: the Dashboard renders only the health and analysis snapshots
  (states, counts, times, topic names and fixed categories by construction) and habit
  review counts with links to the habit files holding `???` proposals (never their text),
  and the panel serves nothing outside memory records and the one configured mission file.
  `.env`, the memory root's `.lock` and any stray file are unreachable.

## What the Memory browser shows

`/memory` lists `people/ books/ preferences/ notes/ habits/` records (pinned `_` files as
`vastgezet`, others `op aanvraag`) plus the root files `person-attributes.md` and
`newspapers.md`. A record page shows the file's raw, unfiltered Markdown (including `xxx`,
`???` and `~~~` lines that `readMemory` hides), an editor, per-line marker controls and its
revision.
Records go through the safe read layer (`_index.lookup`); root files use an explicit allowlist.
Traversal, dotfiles, temps, `.bak`/`~` backups, symlinks (records, directories, root files)
and unknown paths are refused with `403`; a missing record is `404`; a storage failure `503`.
A domain with unsafe entries says so, without serving them.

## Editing, markers, pinning and reset

- **Opslaan** saves the whole record body through the administrator-only
  `MemoryWorker.admin_apply` interface, not a model tool. Every save carries the revision
  that was read. A live write, nightly publication, edit, rename or deletion that intervenes
  causes a conflict (`409`), never a silent overwrite. The page shows the current revision
  and text, and keeps an unsuccessful submitted proposal visible so it can be copied.
  Write and refresh deadlines are distinct: a timed-out write reports **Uitkomst onzeker**
  and retains the submitted proposal, without another write form. It may still finish.
  Wait and reload the current record/overview before deciding whether resubmission is needed.
  A timed-out refresh never erases a known success/conflict result or its submitted proposal.
- Raw saves preserve existing sigils on corresponding lines and never automatically add
  `!!!`. Unchanged physical bytes/line endings remain intact. Use separate marker actions:
  **Accepteren** removes only `???`, leaving `~~~` and never adding `!!!`;
  **Tentatief opheffen** removes only `~~~`; **Autoritatief markeren** adds `!!!`
  without removing hiding markers. **Afwijzen** replaces `???` with `xxx`, or adds `xxx`;
  **Herstellen** removes only `xxx`. Nested Markdown/whitespace prefixes are recognized.
  `xxx` wins; `???` and `~~~` remain hidden even alongside `!!!`.
- `???` lines are proposals from the nightly job (sensitive subjects, inferred habits, and
  habits derived from another `???` line); sensitivity and inference are the model's
  best-effort judgement, only inheritance from a cited `???` line is enforced by code.
  `~~~` lines are tentative: the job removes `~~~` once a habit is corroborated on three
  dates (one with evidence other than answers to Jaapje's suggestions) and deletes a `~~~`
  line after 60 days without new evidence. The Dashboard lists how many proposals wait in
  which habit file, and how many tentative lines exist.
- **Vastzetten / Losmaken** calls the existing revision-checked pin operation: a safe
  no-overwrite rename adds/removes the leading `_`, leaving the contents unchanged.
  Root files have no pin control.
- **Persoonsidentiteit wijzigen** changes a full name or relationship, or adds an alias,
  through the people domain's safe rename primitive and durable intent journal. It preserves
  the pin and unrelated contents. Use this form rather than changing identity fields in the
  body editor. Other facts, including a phone number, can be corrected directly in the editor.
  Near-duplicate person attributes are merged by hand here; no automatic migration runs.
- **Record resetten** requires an explicit checkbox and the current record revision.
  It deletes that record; fixed-topic records are immediately recreated empty.
  **Dit domein resetten…** opens a separate confirmation page with a revision of the whole
  domain, including record contents. Its POST refuses intervening changes, deletes the
  domain's records and recreates the empty fixed skeleton. Reset does not delete diagnostic
  logs, reuse note numbers or discard operational state.
  Accepted record `.bak` files are removed too. Unexpected files, directories or symlinks
  make a domain reset refuse rather than delete unrecognized material.
- Habit resets persist observation floors outside discovery before removing conclusions.
  A following merge cannot use evidence dated on/before the local reset date to recreate a
  removed habit, even with a new ID, key **and destination topic**. Record and domain resets
  both advance the domain-wide observation floor; other topic contents remain unchanged by
  a record reset. Old nightly plans are invalidated. New observations after the floor can
  still be learned. Do not delete the operational
  state directory: doing so discards this protection.
  Reset durability is per file, not an all-or-nothing domain transaction. A storage failure
  can leave a partial reset; a habit floor may already be durable while a record remains.
  `partial_failure`/`outcome_uncertain` never claim complete success. Reload the overview
  before deciding how to retry.

Every mutation uses the same application/advisory lock as live tools and nightly publication.
An external SSH editor that ignores `flock memory/.lock` cannot be made transactional:
revision checks catch prior changes, not an arbitrary non-cooperating writer racing the
last filesystem check. Use the panel or hold that advisory lock for manual maintenance.
Changes are visible on the next read/connection; an existing conversation's seeded prompt
is not rewritten retroactively.

## Mission and nightly analysis (#56)

- **Missie** (`/mission`) shows and edits the file the nightly analysis reads: the
  configured `--habit-mission` / `JAAPJE_HABIT_MISSION` path (default `habit-mission.txt`
  beside `personality.txt`). The panel takes that path from the runner at startup; no
  request can name a path. Only this scope guidance is editable. The code-owned extraction
  instructions are shown read-only (collapsed). They, the schema, topic allowlist,
  thresholds and permissions live in code and cannot be edited; the mission cannot widen them.
- Saving carries the byte revision that was read. An intervening change (another tab, an
  SSH edit before the final check) gives `409` with the current text and the unsaved proposal.
  Nothing is overwritten. The new file replaces the old atomically (private same-directory
  temp, fsync, rename, directory fsync). Textarea CRLF is stored as LF; an empty mission is
  refused because it makes every run fail. A missing mission can be recreated from the
  page. The editor refuses a symlinked, oversized (> 1 MiB) or non-UTF-8 mission (`503`
  with the category; fix it over SSH). The nightly reader follows symlinks, so only a
  non-UTF-8 mission is known to fail every run. I/O runs on the `MemoryWorker` thread, so
  a timed-out save is **Uitkomst onzeker** and bars further writes until it settles. Mission
  saves never change memory write health. The mission is outside the
  memory root and does not take `memory/.lock`. The next run reads the new version; a run
  that is already going may already have read the old one. With the default path, a saved
  mission is a local change to a tracked repository file. Point `JAAPJE_HABIT_MISSION`
  elsewhere to keep it out of `git pull`.
- The Dashboard's **Nachtelijke analyse** section shows the state, last attempt and last
  success (local time), outcome, last failure category, consecutive failures, rejection
  counts by reason, published/failed/uncertain topics and the source window. After three
  consecutive failed runs a red alert with the sanitized reason stays at the top. It survives
  restarts and only a successful run clears it; healthy skips do not. The alert appears only
  in the panel and health. Jaapje never says it to the user.
- **Analyse nu starten** posts to `/analysis/run`. `HabitAnalysis.request_run()` runs
  synchronously on the event loop and the runner owns the background task, so the
  response returns immediately without waiting for Gemini: `202` started, or `409` with a
  clear reason when a run is already going (`busy`; never a second run) or learning is
  disabled. Explicit serialized same-day manual reruns are allowed; only scheduled runs
  deduplicate by local date (`scheduled_date` is shown). Fixed midnight source cutoffs
  and replay floors remain the runner's responsibility. No automatic retries. Stopping or
  unreadable state returns `503`. Dashboard refreshes every 10 s and shows partial/uncertain
  topics without implying complete publication.
  Service installation uses a dedicated writable mission directory:
  `/home/robert/.config/jaapje/mission/habit-mission.txt`. Atomic replacement creates and
  renames a temporary file in that directory: systemd must allow the **directory**, not
  just the existing file, via `ReadWritePaths`. Create the private directory/file before
  service start; parent-directory ownership and mount policy still apply.

## Runtime behaviour

- Each connection gets its own daemon thread (at most 16 open), so a browser's idle
  pre-opened connection never delays a page; a connection that sends nothing is dropped
  after 5 s. Admitted requests are routed one at a time under one lock.
- Health is read on the event loop; memory and the mission file go through `MemoryWorker`,
  so the panel holds at most one storage-queue slot and never touches the PortAudio callback.
- Request lines (which name memory files) are not logged. The `admin_requests` health
  counter counts requests.
- Shutdown runs after audio cleanup and before memory storage closes. It unblocks every open
  connection and is bounded at 5 s; a timeout is a cleanup failure, not a hang.

## Verification

Automated: `tests/test_admin_panel.py`, `tests/test_admin_editor.py`,
`tests/test_admin_mission.py`, plus
`scripts/admin_panel_load.py` (simulated audio path; see ADR-0003). The browser check on
the device is the #54 acceptance step:

1. Start Jaapje normally (`task start -- --input-device XVF3800`) with Tailscale up and
   check for `[Beheer] Paneel op http://100.x.y.z:8080/ (tailscale0)`.
2. Hold a conversation of at least 3 minutes with model speech and barge-ins **without**
   opening the panel. Note the last `[Health]` line's `audio.capture_dropped`,
   `audio.playback_underruns`, `audio.capture_max_age_ms` and `audio.callback_status_flags`.
3. Restart. Hold a similar conversation while a tailnet browser keeps the Dashboard open
   (it refreshes every 10 s) and opens `/memory` and several records, including the largest.
   Also run `for i in $(seq 200); do curl -s -o /dev/null http://<ip>:8080/memory; done`
   from a tailnet machine while Jaapje is speaking. Note the same fields plus
   `counters.admin_requests`.
4. Compare the two runs; listen for audible glitches during panel use.
5. From a non-tailnet LAN device, `curl http://<pi-lan-ip>:8080/` must fail to connect.
6. Stop Jaapje with Ctrl+C while a page is loading; shutdown completes and the final
   `[Health]` line shows `admin_panel.state: stopped`.

### Editor device/browser acceptance (#55)

Use a tailnet browser and disposable test records (or take a private backup first):

1. Open **Geheugen**, then a person's record. Correct the phone number and save. Check that
   existing sigils remain unchanged, the revision changed, and unrelated content is intact.
2. Open **Voorkeuren**, then a habit topic. Click **Afwijzen xxx** on a habit. Check that the
   raw view retains its evidence/metadata and shows `xxx`; restore it and check that only
   that marker disappears. Leave the test habit rejected for the next-connection check.
3. Open an unpinned note and click **Vastzetten**. Check the leading `_` in its new filename
   and that its body is unchanged. Add a person alias using the identity form; confirm the
   new path is used and the person stays pinned/unpinned as before.
4. Keep one editor open in two tabs. Save in the first, then save in the stale second tab.
   The second must show a conflict, the current revision and the unsaved proposal; the
   first save must remain intact.
5. Reconnect the voice session. Ask for the corrected phone number and the pinned note;
   Jaapje must use the correction/note and not offer the rejected habit as positive advice.
   This needs a person speaking to the device; hermetic HTTP tests are not speech evidence.
6. On disposable records only, check record/domain reset confirmations, empty fixed topics
   and the next nightly run's rejection of pre-reset evidence. Cancel once before confirming.
7. While speaking to Jaapje, perform the edits again and compare the audio health counters
   listed above. Verify the form layout/buttons in the actual tailnet browser (no scripts).
8. Put a disposable `- ??? ~~~ …` line in a habit topic. Accept removes only `???`;
   `~~~` and hidden status remain. No `!!!` is added. Tentative removal and authoritative
   marking require separate actions. Reject replaces only `???` with `xxx`.

### Mission and analysis device/browser acceptance (#56)

1. Open **Missie**, change one sentence and save. Check the success notice and new revision,
   and that `habit-mission.txt` (or the configured path) contains the change with LF endings.
2. Open **Missie** in two tabs; save in the first, then in the stale second. The second must
   show a conflict, the current text and the unsaved proposal.
3. Click **Analyse nu starten**: it returns promptly. A simultaneous click is busy; after
   completion another explicit same-day run is permitted. Manual runs do not consume the
   scheduled date. A real run sends permitted diagnostic text to Gemini; use disposable logs.
4. Judging whether the extracted habits are semantically right is human review in the
   habit topics, not a panel check.

## Operational monitoring, restart and diagnostics

Logs attach `LogRing` beside application stdout/journal logging, not console transcript
output. Default retention is 2,000 records, at most 2,002 message characters each plus
bounded source/severity metadata. Secrets, authorization/cookies and URL credentials/query
strings are redacted before storage; inject exact known credential values too. Do not log
conversation content or credentials in the first place. Responses contain at most 200 entries.
Dedicon capability-host URLs retain only scheme/host and a redaction marker: paths
themselves are access tokens and are never retained, even without a query string.
Severity and case-insensitive text/logger search are bounded. Five-second cursor polling
fetches only newer entries; a pause link freezes the cursor and disables refresh, resume
returns to live bottom scrolling. Older pages remain subject to eviction. There is no
per-client retained history or long-lived streaming buffer.
Cursor links include a random ring identity. After process/ring replacement an old
cursor resets to current recent logs instead of waiting for its previous sequence number.

Playback state comes exclusively from the injected event-loop-owned runtime provider:
host focus/players/identity/state/position/duration/queue, conversation and outage.
Unknown/unavailable/stale fields remain labelled; browsing never changes listening.
Dashboard includes outage/suspension. The panel, mission controls and memory worker must
remain alive during suspension, subject to actual network reachability.

Service shows startup-captured git version, PID, UTC start time and random process instance.
Restart requires a fresh one-time instance-bound form and explicit interruption confirmation,
same-origin POST and systemd supervision. Duplicate, superseded and stale forms cannot
request a second restart. `202` is **accepted**, not completed. The injected callback must
request normal orderly checkpoint/cleanup and exit status 75; the tracked service uses `Restart=always`.
Content restores paused and stale tools are not replayed. HTTP loss never proves success:
the verification link compares the prior instance to the actual responder and displays
its current version. Same instance/no response remains uncertain. A new instance proves
only process replacement, not acoustic health or why that replacement occurred.

Audio lists speech XVF3800 and hi-fi PCM2704 identities/availability. Only an explicit,
fresh confirmed POST can request a test; load/reload/status/reconnect are silent.
Signal: 2 seconds, 440 Hz sine, −20 dBFS peak, 20 ms fades, PCM16 little-endian;
speech 16 kHz mono / hi-fi 44.1 kHz stereo. No fallback, loops or recovery retries.
Admission is single-flight; content is checkpointed/paused and remains paused.
Conversation/cues make tests busy; the injected host/HAL arbitration must fence new
activations while rendering. Stop cancels the output; the adapter must silence before
returning. The controller watchdog is 5 seconds plus bounded pause (2 seconds).
Stop/close share one controller-owned shielded cleanup operation. Repeated requests
and disconnected/cancelled HTTP waiters cannot recancel output cleanup or release its
activation lease before the output adapter returns.
Reported completed means output-reported frames, not proof of sound; partial frames or
timeouts are uncertain. Confirm route/sound separately with the user present. This is not
stereo, gapless, AEC, microphone or final acoustic qualification.

Dashboard's explicit repair forms call `HabitAnalysis.repair_state()` or
`MemoryWorker.repair_habit_state(today)` (Europe/Amsterdam date chosen by the runtime,
never supplied by the browser). Repair claims no fabricated success. Habit repair keeps
existing records and durably excludes evidence before the repair date (Europe/Amsterdam).
This differs from explicit record/domain reset floors, which include the reset date. Busy/unavailable/uncertain
results remain visible; after uncertainty wait and reload, do not blindly retry.

Book records and `newspapers.md` are provider-owned projections. Only annotations outside
managed blocks may be edited; managed bytes/marker edits, record resets and books-domain
reset are refused by storage, not merely hidden buttons. Canonical correction belongs to
validated provider/history operations with exact identity/current revision, not model tools.
Regenerating a projection does not reset history; annotations remain separate.

**Voortgang** (`/progress`), linked from Memory and managed records, offers canonical
history corrections for the latest 100 exact displayed source items. It shows entity ID,
kind, label, source version, completion and seconds; absent data stays unknown.
Choose `unheard` or `completed` and explicitly confirm. Each submission uses a fresh
one-time form bound to the displayed history revision and item allowlist. Concurrent
player/history updates conflict rather than overwrite. Conflicts retain the proposed
ID/revision/state and require refreshing; uncertain results warn against blind retry.
No form invokes a model tool, memory progress writer, playback start or network operation.
Without both provider callbacks the page is unavailable, not an independent fallback.

### Runtime injection contract

`AdminPanel(..., logs=LogRing, runtime_state=callable, service=ServiceInfo,
request_restart=callable, diagnostics=AudioDiagnostics)` accepts these optional providers;
missing providers display unavailable, never fabricated idle/success. `runtime_state()`
executes on the event loop and returns a JSON-safe bounded mapping.
Capture `ServiceInfo` once at startup with `capture_service_info(repository)`.
Attach/remove `LogRing` with the runtime logging lifecycle; capture known secrets without
printing them. `request_restart()` is synchronous, nonblocking and only signals shutdown.

Canonical progress requires two **async** optional constructor callbacks:
`progress_snapshot: Callable[[], Awaitable[dict[str, Any]]]` returns
`{revision: int, items: [{entity_id, label, kind, completion, seconds, source_version?}],
total?, truncated?}` from trusted provider/history only.
`correct_progress: Callable[[str, int, str], Awaitable[dict[str, Any]]]` receives the
exact displayed entity ID, expected revision and `unheard|completed`. It performs the
provider's validated current-state correction and returns `status` (`ok`, `conflict`,
`busy`, `unavailable`, `outcome_uncertain`, `partial_failure`). No source error payloads
are rendered. The parent may wrap synchronous canonical history methods in async
owner-loop adapters; callbacks must remain bounded and never play sound or do network I/O.


`AudioDiagnostics(routes=..., conversation_active=..., pause_content=..., play_tone=...,
activation_lock=shared_runtime_lock)` is event-loop-owned. `routes()` returns `RouteInfo`
for `speech`/`hifi`; `conversation_active()` includes activation/model speech/cues.
Pass the same `asyncio.Lock` used for wake activation. The controller holds it across
content checkpoint/pause, the post-acquisition conversation recheck, rendering and output
cancellation cleanup, releasing on every exit. A conversation that won the lock refuses
the test before pause/render. Do not split acquire/release between injected callbacks.
`await pause_content()` checkpoints/pauses content and must not reacquire that lock.
`await play_tone(route, pcm, ToneFormat)` returns `ToneReport(outcome, rendered_frames, reason)`.
It must exclusively lease HAL output, preserve XVF preflight, never use model/convergence
queues, silence on cancellation, and report actual callback-consumed frames.
Runtime cleanup must close diagnostics before HAL and close panel before memory.

### Evidence limits

Hermetic focused tests and a real local browser with temporary fake providers exercise
forms/security/state transitions without physical playback. These do not establish tailnet
isolation, actual output/audibility, durable hardware cleanup or live Gemini coexistence.
Actual-Pi matched disabled/idle versus realistic browsing resource comparison remains an
operator acceptance: record hardware/commit/config/workload/duration, steady/peak CPU/RSS,
event-loop lag, capture drops, playback underruns/faults and browser responsiveness.
Derive a practical budget from measured baseline/headroom; no invented passing thresholds.

Local verification on 2026-11-16: 97 focused admin tests passed; ruff and strict pyright
passed for admin plus the modified administrator backend. Managed Chromium exercised
Dashboard suspension, actual fake playback fields, log filter/search, pause/resume,
proposal acceptance retaining `~~~`, separate tentative removal, silent audio page/reload,
confirmed fake hi-fi start/stop and confirmed fake restart. Restart stayed explicitly
uncertain when the same instance returned. All files/providers were temporary; no HAL,
physical playback, live Gemini, actual systemd restart or tailnet/device isolation was tested.

Additional managed-Chromium `/progress` visual check used temporary fake canonical
callbacks only: revision 7 displayed the exact source row, version, 12.5 seconds,
`unheard` state and confirmation/select controls. Browsing/reload made no correction.
Selecting/confirming `completed` returned `ok`; refreshing showed revision 8/completed.
A second confirmed `unheard` proposal raced a simulated canonical update and rendered
`conflict`, retaining exact ID/revision 8/state with no retry form; refresh showed
revision 9 still completed. No HAL, audio/source/account calls or real provider were
configured. Browser/fixture and temporary state were removed afterward.


## Conversation recording and inspection (#117)

Open **Gesprekken** (`/conversations`) to inspect canonical text sessions and optional
audio recordings. This is private caregiver diagnostics, not a second recorder for habit
learning. Old text remains inspectable with audio off; an audio recording may have no
transcript when Live setup failed or text persistence was disabled.

### On/off and storage

The deployed template supplies a private per-instance SSD recording root and required
mount. Manual launches use paired `--conversation-recording-dir` and
`--conversation-recording-mount` flags (or the corresponding
`JAAPJE_CONVERSATION_RECORDING_DIR` / `JAAPJE_CONVERSATION_RECORDING_MOUNT` variables).
The capability is unavailable when not configured; nothing falls back to SD storage.

Recording is initially **off**. Select **Aan**, explicitly confirm and save the current
revision. The setting persists across restart and applies to the **next** activation,
not halfway through an existing conversation. **Uit** immediately fences new audio,
finalizes any captured portion and preserves old recordings. Conflicting edits require
reload; uncertain/partial persistence must not be blindly retried. Unsafe/corrupt/lost
initialized settings refuse recording instead of guessing that consent remains valid.
Text logging/learning has its own flags; audio off does not disable it, and
`--no-transcripts` does not turn separately enabled audio off.

Default audio retention: **14 days or 20 GiB**, whichever is reached first, plus a
two-hour per-interaction limit. Active files are protected; saturation/queue/storage
failure is visible, not permission to slow voice or call an incomplete file complete.
Age cleanup also runs while recording is off. Canonical text, music, memory and provider
history are outside audio pruning. Downloaded copies/backups are outside this policy.

### What the WAV means

Each interaction is a stereo, 16-kHz PCM16 WAV:

- **Left:** processed XVF3800 ASR microphone, before playback gating. It can contain
  attempted interruptions Gemini never received, nearby speakers and residual echo.
- **Right:** final post-gain speech-device PCM rendered by HAL, including listening cues
  and local feedback within the interaction. Generated/queued-but-unplayed model audio
  is not archived.

Ordinary idle-room audio and uninterrupted book/newspaper/music playback are not
archived. Only the validated current wake utterance may be included before detection;
an uncertain boundary is not permission to save earlier room conversation. Failed
activation may therefore contain feedback/missing context rather than the lost command.
Turning off/new activation/cleanup fences prevent later room audio entering the file.

The common timeline is approximate callback/DAC scheduling evidence. Sample continuity
reconciles small callback jitter; explicit gap reasons, hardware overflow/underflow,
partial/recovered outcomes and unknown provenance remain visible. A waveform is not an
external acoustic recording or proof the user heard it. Muted output remains silent in
the right channel. For latency qualification use the separate consented measurement.

### Inspecting and downloading

1. Choose an audio recording to view time, duration, outcome, gaps and association.
2. Finalized audio offers native **play/pause/seek** controls and **WAV downloaden**.
   Nothing autoplays; page load/reload never plays through Jaapje or changes its focus.
   Browser playback is on the administrator's device. Active/unsafe/missing audio says
   unavailable rather than serving a half-written file.
3. Follow **Gekoppeld canoniek transcript**, or choose a text session directly. Actor,
   time, tool outcomes and interrupted/unfinished/render state are shown as escaped
   canonical records. Generated text is labelled as not proven heard.
4. Follow continuation pages for more records. Discovery/body/output work and issued
   cursors are bounded; pages report examined coverage, not a complete global chronology.
   Reload the list if a cursor expired. Missing history is not fabricated as an empty
   successful conversation.

Audio supports private GET/HEAD/byte-range streaming without loading the whole WAV or
holding serialized page routing during a slow transfer. Host/common same-origin controls,
explicit cross-site media refusal, no-store/nosniff and script-free CSP remain enforced.
Opaque issued IDs never name arbitrary filesystem paths. Tailscale is still the access
boundary; there is no new password or at-rest encryption. Obtain participants' recording
consent and keep downloads/screenshots private. Real-device coexistence, actual consent
and tailnet validation remain part of first-release acceptance.

