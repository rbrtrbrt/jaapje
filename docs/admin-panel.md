# Admin panel (#54–#56)

A web panel served by the voice runtime itself, for the administrator over Tailscale.
**Dashboard** shows the live `RuntimeHealth` snapshot and the nightly analysis status;
**Geheugen** browses and edits every memory domain; **Voorkeuren** groups preferences and
habits; **Missie** edits the habit mission. The PRD's other screens
(Logs, System, Terminal, Audio) are not built yet. Why a stdlib server on its own thread:
[ADR-0003](adr/0003-admin-panel-stdlib-thread.md).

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
- New or changed nonblank physical lines receive **`!!!`** after whitespace and all nested
  Markdown structural tokens (`> -`, headings, numbered bullets, etc.). Unchanged lines,
  comments, evidence and their original line endings are preserved; browser textarea newline
  normalization does not rewrite untouched lines. Editing a corresponding `xxx` line does
  not restore it: stable habit IDs are matched before prose, not by replacement position.
  Explicit submitted rejections stay attached to their lines; unrelated inserted lines do
  not inherit rejection merely because they precede an edited rejected line. Without IDs,
  ambiguous multi-line rewrites cannot establish correspondence; use the per-line controls
  to reject/restore explicitly. Markers apply to one physical line, not the paragraph below.
  A review decision is not an edit: a line whose only change is deleting `???`/`~~~`
  (accept), optionally adding `xxx` (reject), does not receive `!!!`.
- **Afwijzen xxx** adds a rejection marker to the selected line, replacing a `???`
  proposal sigil when there is one; **Herstellen** removes only the three `xxx` characters.
  **Accepteren** (shown only on `???`/`~~~` lines) deletes `???` and `~~~`, so Jaapje uses
  the line from the next connection. None of them rewrites the line's metadata, evidence,
  whitespace or an existing `!!!`. A separator added for a marker can remain after restoring.
  The administrator always sees rejected, proposed and tentative lines; voice reads still
  filter them.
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
  clear reason when a run is already going (`busy`; never a second run), today was already
  attempted (one attempt per local date, including manual runs and failures, with no
  retries), or learning is disabled. If the runtime is stopping or the analysis state is
  unreadable, the response is `503`. Watch the outcome on the Dashboard (refreshes every 10 s).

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
   the changed phone line has `!!!`, the revision changed, and unrelated content is intact.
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
8. Put a disposable `- ??? ~~~ …` line in a habit topic. The Dashboard must count one
   proposal and one tentative line and link to that topic. Click **Accepteren**: both sigils
   disappear, no `!!!` is added and the counts drop. On a second `- ??? …` line click
   **Afwijzen xxx**: `???` becomes `xxx`.

### Mission and analysis device/browser acceptance (#56)

1. Open **Missie**, change one sentence and save. Check the success notice and new revision,
   and that `habit-mission.txt` (or the configured path) contains the change with LF endings.
2. Open **Missie** in two tabs; save in the first, then in the stale second. The second must
   show a conflict, the current text and the unsaved proposal.
3. On a day without an attempt, click **Analyse nu starten** on the Dashboard: the page
   returns at once with "Analyse gestart". Click again while it runs: "er is geen tweede
   gestart". Wait for the Dashboard to show the outcome: success/skip with rejection counts
   and topics, or a sanitized provider category such as `extraction_provider_error`.
   Running the analysis consumes that night's attempt. Use a test runtime whose memory/logs
   you may change; a real run sends permitted diagnostic text to Gemini.
4. Judging whether the extracted habits are semantically right is human review in the
   habit topics, not a panel check.
