# R1 first-release acceptance plan

**Draft for the operator; not a release approval.** Scope: [product contract #67](https://github.com/rbrtrbrt/jaapje/issues/67), all owners #68–#94, and the user's subsequent decisions. This document schedules work; writing it does not run that work.

The [caregiver conversation-recording follow-up #117](https://github.com/rbrtrbrt/jaapje/issues/117)
adds consent, enabled/disabled resource comparison, archive inspection and independent
retention checks to steps 11 and 13; it does not waive any existing acoustic gate.

Initial code baseline: **`R1` at `6d2d6ba42a`**, followed by #117's recording changes. `R1` is case-sensitive; the older lowercase `r1` branch/PR is not this candidate. Record the exact chosen release commit before testing. Later documentation-only commits need not invalidate audio evidence; changes to runtime, models, voices, gain, devices, firmware or configuration require rechecking the affected gates.

Use [DEPLOYMENT.md](../DEPLOYMENT.md) for installation/backup/promotion commands, the [evidence ledger](memory-release-acceptance.md) for observed results and limits, and [admin-panel.md](admin-panel.md) for browser procedures. The issue specifications remain the source of acceptance thresholds.

## Who does what; safety rules

- **Agent-assisted:** automated checks, private evidence collation, measurement tooling and diagnosing failures. These do not replace a person hearing the actual outputs.
- **Operator/caregiver present:** authorize each recording/playback window, supervise hardware, source/account effects, network faults, installation, restart and rollback. The eventual user need not operate shell commands or endure fault injection.
- **User with caregiver:** a short supervised ordinary-use trial, preference/voice comfort and review of learning from approved real conversations. Do this only after operator qualification.
- Run destructive/failure fixtures against **Testing or disposable copies**, never the user's Production memory/history. Back up first. Do not fill the real SSD, corrupt its only state, pull a mounted SSD, or hard-cut power to simulate a crash.
- One audio owner: stop both services and manual voice processes before standalone audio harnesses. Never run a second player/recorder through Jaapje's devices alongside its HAL.
- No routine firmware flashing, `setup-pi.sh`, cache wipe, blanket reset, account retry loop or automatic fallback to another model/provider/output. Stop at the first unsafe outcome.
- Detailed logs, user text, recordings, source URLs and account evidence stay private on approved storage. Publish only sanitized summaries. Subscriber capability URL paths are secrets too.

### Agreed configuration, not new questions

Jaapje conversation and all local announcements use **Tova (female)**; Trouw narration uses **Kore**; NRC narration uses **Sulafat**. Book recordings keep their original narrator. All three download/offline/private-text-TTS authorization gates have been approved; verify their private deployment settings rather than asking for approval again. New installations still default to denied.

The accepted wake limitation is a bounded, known-start, silence-delimited utterance that may include the keyword, **not a claimed exact post-keyword cut**. An ambiguous start, missing frames or overflow must request repetition, never silently send a truncated command. Record this accepted deviation against #69; it does not waive actual wake, interruption or no-preactivation-upload qualification. Lost/failed activation drops pending starts; restored connectivity requires a fresh explicit request. Direct NRC tools/RSS are not a voice fallback.

## Evidence and release decision

For every scenario record: owner issue, date/operator, code commit, locked SDK/model and requested voice, configuration, hardware/firmware/DSP, output route and real gain, room/placement/distance, source/material identity, duration, attempts/successes, timing method, observed result, failures and a private evidence reference. Separate **PASS**, **FAIL**, **BLOCKED** and **NOT RUN**. An accepted request, transcript, queued audio or UI label is not proof of physical sound or hearing.

Keep one evidence record per shared trial and link it from the other issues. Move an issue to In Progress while executing its gate; leave it Waiting with the concrete blocker when appropriate. Mark Done only when its acceptance is satisfied. Existing component completion is not evidence for a different device/live gate.

Known starting limits: the full **1,902-test** result predates the voice follow-up; **172 focused tests**, Ruff and strict Pyright cover the later changes. Cached wake recordings, a microphone-free Live setup, generated announcement files and fake-provider browser checks passed within their recorded scope. **No complete personal DAISY package, final acoustic qualification, real hi-fi/gapless pass, deployed tailnet/resource/restart pass or selected-real-user-log learning acceptance is established.** Permissions are approved; source delivery and physical behavior remain unproved.

## Ordered checklist

### 1. Freeze the candidate and prepare a reversible maintenance window

**Owner:** operator, agent-assisted. **Issues:** #93, #94.

- [ ] Choose the exact candidate commit and record intended models, voices, gate settings, gains, device identities and release configuration. Include the LiveKit WakeWord 2 model `wakeword-training/jo_jaapje.onnx` and threshold `0.80`. Reconcile accepted deviations with owner issues before calling them complete.
- [ ] Inspect the existing deployment checkout's local changes without discarding them. Stop both instances/manual launchers before changing that checkout. The implementation worktree `/home/robert/jaapje-r1` is not an installed deployment.
- [ ] Take consistent private backups of memory, hidden initialization markers, external operational state, canonical provider/music history and SQLite sidecars, mission and configuration. Back up credentials separately. Record the old compatible code/config and a restore procedure; preserve failed state for diagnosis.
- [ ] Arrange a local recovery path before network/boot faults. Agree a safe listening level, recording location and present-operator consent. Identify representative authorized book/papers and an administrator-owned FLAC/MP3/M4A-AAC corpus, including vocal, instrumental, stereo, adjacent gapless tracks, a multi-disc classical work and distinguishable recordings. The documented `/mnt/ssd/music` root was absent in the latest inspection; identify/supply the real library before music acceptance, not an empty directory or tone fixtures.

**Pass:** a reproducible candidate, recoverable state and safe test window. No installation/promotion while these are uncertain.

### 2. Run current automated checks and prepare honest measurement

**Owner:** agent-assisted; operator for the audio smoke. **Issues:** #68–#94, especially #71/#72/#88/#93/#94.

With both services/manual audio stopped, use the deployment runbook to select the candidate, then:

```bash
cd /home/robert/jaapje
export PATH="$HOME/.local/bin:$PATH"
uv sync --locked --dev
uv run pytest -q tests/test_wake_word.py
task test-wake-word -- --detector livekit --model wakeword-training/jo_jaapje.onnx --reference-dir tests/fixtures/wake_word --snr inf
# With the user's approval and presence:
task check
```

- [ ] Require each synthetic “Jo Jaapje” clip to wake and all ten real “Jaapje” clips and TV/radio negatives to stay quiet. Report any false wake; do not retune on these clips. The cached detector results above are historical only.
- [ ] Record command outputs on this candidate. `task check` includes physical `test-audio`; hearing the intended route and final `HAL test geslaagd!` are required, not just a device list. Inspect warnings/failures, rather than treating process startup as success.
- [ ] Have a reviewer check new/changed tests as well as code: assertions must establish their named consumer-visible behavior. Keep failures/regressions fixed before continuing; rerun the affected checks after a fix.
- [ ] Prepare timestamps at actual speech onset/keyword end, local detection/gate, queue clear, provider interruption and physical output. Use a consented external recording/loopback where necessary; a log timestamp alone cannot measure speaker silence or stereo/gapless continuity.
- [ ] Observe actual Live connect/close and microphone-send boundaries, distinguishing active conversation from empty recovery probes. If existing telemetry is insufficient, prepare a bounded, redacted measurement harness first. TLS packet counts or a Dashboard label alone do not establish which microphone bytes were sent.
- [ ] Prepare actual-Pi CPU/RSS, event-loop lag, capture-drop and playback-fault measurements for step 11. Simulated load scripts are not its substitute. Any required fault-injection/inspection harness must exercise the production owners; do not invent an unavailable CLI or replace the player with a fake.

**Pass:** current checks succeed and each later numeric claim has an available measurement method. Do not attempt unmeasurable qualification and then infer a pass.

### 3. Provision Testing, verify private storage and fail-closed startup

**Owner:** operator, agent-assisted. **Issues:** #68, #79, #81, #82, #84, #86, #87, #88, #94.

- [ ] Follow the deployment runbook for the real Pi 4, intended read/write SSD mount, adequate supply/hub, named XVF3800 and PCM2704 routes, pinned XVF binary/firmware/DSP and shared audio lock. No device-index assumptions or SD-card fallback.
- [ ] Install private service settings, dedicated mission directory and isolated Testing roots. The implementation worktree's `.env` is **not** the service environment file. Verify the three approved policy gates and `JAAPJE_DATA_DIR`; content tools must really be registered. Enable the approved SSD diagnostic profile and check its mount/device validation, private access and retention: approximately twelve months or 5 GB, whichever comes first. This is independent of content-cache retention; journal/log-ring redaction is not blanket transcript privacy.
- [ ] Start only `jaapje@testing.service`. Verify local listening without an idle Live session/upload, correct version, actual root paths, safe health and no secrets in journal/panel. Confirm model/config precedence and no model fallback.
- [ ] Exercise missing/invalid configuration, unavailable intended output, invalid pinned preflight/configuration, absent SSD and unavailable admin bind using safe Testing fixtures/controlled startup. No unsafe microphone forwarding, wrong-output fallback, SD writes or fabricated success. A missing tailnet bind degrades the panel, not voice or public-network isolation.
- [ ] Verify initialized memory/habit/note-state loss refuses affected writes while safe reads and unrelated services remain available. Use disposable copies and existing automated fault coverage for low-level partial-write/disk-full/rename cases; never destroy the only live state.

**Pass:** real Testing deployment works; unsafe dependencies refuse honestly. Keep Production disabled.

### 4. Clear the account/source blocker before scheduling book qualification

**Owner:** operator/provider support, agent-assisted. **Issues:** #73, #74, #75, #76.

- [ ] Inspect current loans and outstanding preparation status before any mutation. Earlier personal-book preparation repeatedly returned upstream HTTP 500; a final cancelled request had an unknown outcome. Establish quota/charge/remote-operation status with account/provider evidence or support. **No blind `createZip` retry loop.**
- [ ] Before another book preparation, record a bounded explicit account/download budget after resolving the previous attempts. Existing authorization gates are approved, but the earlier one-borrow allowance is not an unlimited retry allowance; public monthly limits are not known remaining quota.
- [ ] Obtain one authorized **complete, validated personal DAISY package** through the supported account flow. Verify source/edition identity, complete archive/integrity and source navigation. A public sample, manifest, first chapter, synthetic ZIP or HTTP login success does not close this gate.
- [ ] Confirm current daily **Trouw and NRC EKT** editions, full authorized requested text through the Chromium reader, publication date/edition identity and available source headings. Repeat authenticated discovery/extraction on **multiple actual publication days**, recording date, examined coverage and completeness for both papers; the contract specifies no fixed reliability duration. Distinguish unavailable editions from failed/unknown discovery. No weekly-spoken/wrong-date/direct-site/RSS substitute.
- [ ] Choose a small authorized article from each paper for real `gemini-3.8-flash-tts` generation, record usage, and validate complete local playable audio plus requested Kore/Sulafat identity before playback. Check the host refuses stale/wrong-voice artifacts rather than silently reusing them.

**Pass:** usable exact-source book and both papers are available. **A complete personal book remains a release blocker if provider preparation cannot deliver it.** Continue independent acceptance work, but do not relabel the book path passed.

### 5. Check actual outputs, voices, local controls and source selection

**Owner:** operator listening, agent-assisted. **Issues:** #74, #75, #77, #78, #80, #92.

- [ ] Start low, then use the intended deployed level. Hear an ordinary Tova conversational reply, Trouw/Kore and NRC/Sulafat articles, and the recorded book narrator. Confirm Dutch pronunciation, intelligibility and distinguishable paper voices; a successful API request alone is insufficient.
- [ ] Run confirmed speech and hi-fi diagnostics, once per route. Verify intended device, stop/max-duration behavior and silence after cancellation. Page load/reload must be silent. Busy conversation/cues must refuse a competing test; diagnostics pause content and leave it paused. No missing-DAC fallback and no AEC-convergence credit from diagnostics.
- [ ] Verify supported reading speed endpoints and an intermediate value without pitch distortion, source-aligned navigation and independent music level. Requests outside 0.5–2.0x require correction, not silent clamping.
- [ ] Set shared speech/reading volume and a different music attenuation; restart and verify both remembered values. Music default is 50/100 and never amplifies beyond source. Check protected preference validation before any audible side effect.
- [ ] Exercise music catalog selection on real tags: work/movement/recording distinction, complete versus partial multi-disc works, ambiguous track numbers, near-match confirmation and the frozen three-choice/ordinal interaction. No guessed filename order or model-selected filesystem path.

**Pass:** correct real routes/voices and truthful selection/controls. The diagnostic tone is not stereo/gapless/AEC qualification.

### 6. Exercise normal activation and conversation/content handoffs

**Owner:** operator speaking/listening, agent-assisted observation. **Issues:** #68, #69, #73, #78.

Repeat the sequence from idle, a book, Trouw, NRC and music; keep source identity/position/queue evidence:

- [ ] Say **“Jo Jaapje, hoe laat is het?”** in one breath without waiting for the beep, from about 1 m and from the normal listening position. Check that the answer fits the entire question. Content pauses locally before cloud setup; one activation opens at most one conversation. The beep acknowledges detection promptly. Speech before, during and immediately after it survives connection delay without truncation or duplication. Deliberate ambiguous-start, capture-gap and overflow cases give repeat feedback and send no stale command later.
- [ ] While listening locally, try “Jaapje” alone, “Jaapje, hoe laat is het?” and “Ja Jaapje”. None should activate. Repeat the positive and negative trials with classical music on the hi-fi. Check two consecutive wakes, the second immediately after the first conversation ends.
- [ ] Speak several healthy followups without another wake word. Check rising/falling cues and end by explicit goodbye, authorized content start, and 30 seconds without user speech **after actual reply playback ends**. Long queued/playing replies and foreground tools must not trigger early timeout; accepted background jobs need not keep the session open.
- [ ] Bare “Jo Jaapje” offers resume and waits. Decline, remain silent, ask an unrelated question, browse or edit the queue: nothing resumes automatically. Generic continue uses last active/explicitly selected source, not the most recently browsed result; ambiguity clarifies.
- [ ] Explicitly resume the exact paused item. Switch sources, finish the Live connection and verify SDK cleanup does not erase newly authorized content. Failed/closing-cue/unsafe-cleanup activation must drop pending starts.
- [ ] For previously playing music only, a successful same-activation volume-only command may resume. Already paused, mixed question, error, old/superseded activation, queue edit and bare wake may not.
- [ ] Observe a background provider preparation completing after conversation end: no unsolicited Live/speech/autoplay; next explicit activation can inspect status. Confirm one original function response and no duplicated lending/download effects.

**Pass:** expected commands work, focus is exclusive, no surprise resume/replay or competing capture owner. Record accepted wake-boundary refusals as refusals, not successful command recognition.

### 7. Qualify conversational barge-in and hardware AEC early

**Owner:** operator; evidence owner #71. **Issues:** #68, #71, #94.

This is a known risk: historical isolated short “Stop” did not by itself supply the retained gate's required active duration. Do not assume that fix/component evidence closed the final gate.

- [ ] Recommended sampling plan: **20 isolated short “Stop” attempts and 20 longer interruption phrases**, with no following phrase rescuing a short-word attempt. Each category needs **at least 16/20 physical speaker stops within 1.5 seconds of actual speech onset** (the contractual ≥80%). Also record interruption-detection latency separately and verify the new request is understood/answered.
- [ ] Measure speech onset, gate confirmation, provider interruption, app clear and physical silence separately. Late audio from the interrupted turn must not leak back out.
- [ ] Run **at least 30 minutes continuous audible model speech** in a quiet room: **zero false self-interruptions**. Cover onset/restarts/sustained output and reproduce the eight historical failed scenarios in [spike-22-aec-plan.md §§0.1–0.10](spike-22-aec-plan.md), recording exclusions. Muting, local TTS/content/cues or a short trial do not satisfy the model-speech gate.
- [ ] Measure ASR residual echo with audible output: **no more than room-noise floor +6 dB**. Record actual gain/reference/placement and convergence; only physically emitted model audio counts toward runtime convergence.
- [ ] Verify saved correct DSP/reference state after **three cold boots and three safe physical USB replugs**. Stop/shut down cleanly before power cycling; do not simulate a crash by cutting power. Re-identify devices after replug and verify safe cleanup/startup without manual DSP repair.
- [ ] Exercise invalid reference/configuration refusal with a controlled, reversible procedure. Never blindly change DSP knobs. No unsafe forwarding or pretend recovery; if the physical negative case cannot safely be executed, leave its evidence limit open rather than borrowing a simulated pass.

**Pass:** all acoustic thresholds and reproducibility gates pass on the deployed settings. A failed short-Stop/false-interruption gate blocks release pending a fix and affected retest; do not silently relax it.

### 8. Qualify idle/reading/music wake behavior and real hi-fi playback

**Owner:** operator; shared wake evidence owner #72, player evidence #78. **Issues:** #69, #72, #74, #75, #78.

- [ ] Observe **≥30 minutes idle local listening** and **≥30 minutes narrated reading in total**, covering the actual book, Trouw and NRC with duration per source recorded. Record idle CPU use and dropped capture frames. Exercise onset/restarts/sustained output and repeated wake→pause→connect/cue/continuous-command→multiturn→end/start/inactivity cycles. Record deliberate attempt counts and outcomes separately for each source/state.
- [ ] Require **zero false activations, stuck capture, overlapping owners, stale command replay, lost positions/queues or surprise resume**. Observe actual outbound connections/sends: no idle/preactivation mic upload or standing Live; identify bounded empty recovery probes separately.
- [ ] Play representative vocal and instrumental material through the real PCM2704/external hi-fi for **≥30 minutes with 20 deliberate wake words**. Require **zero false activations and ≥19/20 with music silent ≤1 second after keyword end**. Separately verify **silence ≤500 ms after local detection or resolved local pause/stop**; do not mix these timing anchors with conversation speech onset.
- [ ] Verify local music start **≤1 second after selection resolution/any required warning finishes**; report cloud interpretation separately. Repeat lifecycle/focus/volume-only cases during the real music trial, not a fake player.
- [ ] Verify real PCM2704 **44.1-kHz stereo PCM16** channel separation and continuity on representative supported FLAC/MP3/M4A-AAC adjacent tracks, including movements/disc boundaries and intentional source silence. Use listening plus emitted-frame/reference and real-output measurement; analog/lossy captures need their alignment limits documented, not byte-exact comparison. No extra silence, lost/duplicated frames, crossfade, downmix or lossy re-encoding. Missing/contradictory encoder delay/padding metadata must expose `continuity_unverified`, not claim gapless or trim intentional silence; each promised supported case still needs actual musical continuity evidence.
- [ ] Exercise append, play-next after the complete current work (including cross-disc movements), explicit after-this-track, stable future-item remove/clear and next/previous boundaries. Browsing/rescan/failed starts do not change recency; actual emission does, including mute. Natural queue end stops without repeat/discovery. Restart with the exact recording/track/ordered remainder/source position/level restored **paused**; changed/missing files never silently remap identity.

**Pass:** #72's physical wake targets and #78's actual player/stereo/gapless contract both pass. Run the shared music wake trial once and link it; a tone or prerecorded clips cannot replace it.

### 9. Exercise real reading, history, retention and crash recovery

**Owner:** operator, agent-assisted. **Issues:** #73–#78, #83.

- [ ] Through actual Live declarations exercise all eight provider tools (`pl_browse`, `pl_inspect`, `pl_listen`, `pl_control`, `pl_lending`, `pl_library`, `pl_history`, `pl_status`) and the six music tools in the real journeys. Include stable/expired choices, a supported filter, pagination/continuation, truthful coverage and local-only status/control/history. Schema acceptance alone is not an executed workflow. Use deterministic regressions for exhaustive invalid/uncertain/destructive cases; enumerate any remaining live-unverified supported account mutation rather than claiming it passed.
- [ ] Browse/inspect/listen to the real book, navigate source hierarchy/pages where present, seek **back 15 source seconds**, replay an excerpt then pause at its original anchor, undo a seek, and create/return to an exact-version bookmark. Exercise 0.5/1/1.5/2.0x across a real file/clip boundary. Require a complete download and checked navigation before chapter playback; each MP3 must validate before emission. Seek ahead during validation, verify waiting and cancellation, and confirm a late failure stops only the affected copy and prevents offline publication. Missing/unsupported alignment is explicit, never guessed.
- [ ] For both papers browse actual page-one headlines, sections and articles; read/interrupt/resume/advance and inspect a full article plus an explicitly larger requested scope. Verify requested-body coverage, typed-block order, no duplicate lead/headline/byline and declared omissions. No second summarizer or invented book transcript. After unrelated browsing, “this article” remains the actual playing item; changed rendition/version cannot silently inherit incompatible seconds.
- [ ] Check paper completion/next-article preparation and explicit paper preference priority, with no invented “mostly read” switch threshold. Cancellation, expired timers, stop during preparation, superseding play and revoked policy fence late results. Library preparation never starts playback; remote return, local deletion and history forgetting are independent operations. Only bounded expressly authorized account changes may be tried, with final-state/effect reconciliation; do not manufacture uncertainty or a subscription merely to exercise a tool.
- [ ] Compare actual rendered source position with canonical history, `/progress`, managed book/newspaper projections and next-conversation summaries. Backward seek is truthful; playing one chapter does not mark the whole book finished. Unheard/generated/queued audio does not advance progress.
- [ ] On disposable Testing history, perform an authorized current-revision correction, then a stale correction: conflict retains the proposal and cannot overwrite new progress. Distinguish `not_completed` (position retained), `unheard` (scoped position/completion cleared), and completed; a correction is not proof of hearing. Annotation edits survive projection regeneration; managed raw edits/resets are refused. Removing cache/projection never resets canonical history. Verify seven-Amsterdam-calendar-day summary pruning separately from seven-day audio expiry and diagnostic retention.
- [ ] For each book/article/music process-crash trial, correlate emitted **source-time** progress with the durable checkpoint, including fast reading. Wall-clock seconds and decoded look-ahead are not the replay bound.
- [ ] Restart after clean pause, then use a controlled **process** crash against Testing (not power/SSD removal). Verify paused exact-source restoration with **≤5 source seconds replay**, preferring replay over skipping unheard material. Exercise book/article/music ownership as applicable; verify bounded cleanup and no stale request/remote-effect replay.
- [ ] Use disposable artifacts plus automated fault coverage to verify protected in-use/current books, unfinished-book eviction last, the 80% filesystem cap, seven-day article expiry and finishing an already-playing expiring article before eligible deletion without extending rights. Inspect actual deployed storage paths/permissions. Do not fill or mass-delete the real library to prove eviction.
- [ ] Distinguish authentication/download/TTS/file/DAC errors from global connectivity loss. Refuse honestly, preserve current audio/plan as specified, expose preparation status/cancellation, and never automatically repeat an uncertain quota/remote mutation.

**Pass:** complete real content path, truthful provider-owned progress and durable bounded recovery; tests/fixtures cover dangerous edge cases without risking real history.

### 10. Exercise Internet/Live loss and prerecorded recovery policy

**Owner:** operator with a reliable recovery path. **Issues:** #69, #70, #72, #88, #94.

Use Gemini-only blocking while keeping the tailnet available for admin checks; separately test real Internet loss without assuming remote admin remains reachable. Do not firewall away the only recovery path.

- [ ] Start a qualifying failure, record **first detected failure** separately from cable/firewall time, and recover before two minutes. Repeated/flapping failures must not reset the monotonic deadline. Already unpaused local audio can continue; wake pauses immediately. A failed activation gets one short Tova grace message; passive failure does not interrupt content for that message. No lost/restored pair if recovery completes within grace.
- [ ] Repeat past **two minutes** in idle and actual book/paper/music routes. Preserve exact checkpoint, fence stale starts, then require **two seconds of actual output silence before** the one prerecorded lost-service message. Verify heard wording/voice/level; no cloud TTS dependency.
- [ ] While suspended, spoken instructions/content starts are refused and not retained. Reachable Dashboard/logs/memory/mission, explicit diagnostics and safe restart remain usable without re-enabling voice/content. Source-local errors alone do not enter global suspension.
- [ ] Observe recovery probes during grace and suspension: no microphone/cues/prewarming, actual bounded Live setup then closure, shared activation ownership; intervals start at 5 seconds and back off to 60 seconds, 15-second attempt timeout. Network-only success must not declare Live restored.
- [ ] Restore required Live connectivity. Hear one Tova restored announcement, then local listening only. Everything stays paused; failed/lost activation, old tool/job starts and unavailable-time commands never replay. A fresh explicit request is required.
- [ ] Verify the Tova repeat/incomplete announcements through the agreed overlong/uncertain/cue cases too. Check cancellation/shutdown cannot produce late warnings or a second probe/session owner.
- [ ] During both restoration and repeat guidance, listen for “Jo Jaapje”. Stay silent through playback and its echo: neither message should trigger a wake. Then verify a deliberate “Jo Jaapje” works after each announcement.

**Pass:** observed deployed audio, connection and send behavior matches the policy; fake clocks alone do not close this gate.

### 11. Qualify the actual tailnet panel, security and resource headroom

**Owner:** operator with an actual tailnet browser; evidence owner #88. **Issues:** #88–#92, #94.

- [ ] Browser-test Dashboard/Memory/Logs/playback during real conversation and local content: actual play/pause/wake/resume/completion, process replacement and suspension. Identity/position/queue/conversation/outage are truthful; unknown/stale remains labelled. Browsing/reloading changes no listening state.
- [ ] Exercise log filters/search/auto-scroll pause/resume, large histories, bounded eviction, a slow/disconnected client and a failed source. After process replacement an old log cursor resets. No unbounded memory, blocked audio or secret/capability-URL disclosure.
- [ ] From a real tailnet browser verify allowed access and same-origin writes. From non-tailnet LAN/public paths verify no access. Exercise bad Host/origin and safe memory endpoint boundaries; no Funnel, arbitrary files/commands, traversal/symlinks/backups or exposed operational state. Use automated coverage for malformed/oversized/chunked request combinations rather than dangerous public exposure.
- [ ] Perform **one matched actual-Pi resource comparison**: panel disabled, panel idle, and realistic Dashboard/Memory/log/playback browsing under the same recorded voice/content workload and duration. Extend the existing [device procedure](admin-panel.md#verification) to logs/playback and all three modes. Record steady/peak process CPU/RSS, event-loop lag, capture drops/age, playback underruns/faults, callback flags and browser responsiveness.
- [ ] Include **Gesprekken** while recording is disabled and enabled: explicit consent/revision toggle, persistent next-activation enable, immediate off, no idle-room archive, retained old audio, linked transcripts and native administrator playback/download. Compare actual-Pi audio/CPU/RSS/SSD behavior under recording and concurrent inspection; browser playback must not acquire Jaapje's devices or change focus. Inspect genuine missed/short interruptions and partial/gap metadata. Verify independent text/audio retention and no SD fallback using safe fixtures; do not infer hearing/timing from the archive alone.
- [ ] From measured baseline/headroom, document a practical CPU/RAM budget and acceptance rationale; no numeric budget is currently established. Preserve acoustic targets, responsive controls and bounded resource use. A simulated load test or invented threshold is not a pass. Other admin issues reuse this comparison.
- [ ] Confirm panel bind failure leaves voice usable without public fallback, and shutdown with pending/slow requests completes within bounded cleanup. Document delayed-tailnet startup/restart limits.

**Pass:** deployed security and actual coexistence, not localhost/fake-provider proof. Resource acceptance needs a documented measured budget, not just “seemed fine.”

### 12. Exercise explicit memory, preferences and administrator corrections

**Owner:** operator using synthetic identities/data, agent-assisted. **Issues:** #79–#82, #89, #93.

- [ ] On fresh Testing state verify gezellig/Trouw fallback without writing a false explicit preference. Set/correct preferences/personality by voice, including unpinned settings, and verify them on the next conversation and restart. Explicit settings override habits/defaults; pinning changes visibility, not authority. Recheck speed/shared speech versus independent music level from step 5.
- [ ] Ask for a known person fact, an unknown fact and an ambiguous alias/relationship: correct selective recall, no fabrication, clarification before ambiguous writes. Create/update full-name/relationship/alias identity, rename and pin/unpin; preserve other fields and registry identity.
- [ ] Add dated Dutch notes, including relative dates around Europe/Amsterdam boundaries, list/remove an exact note and restart. IDs never reuse; ambiguous dates/removals clarify rather than delete the wrong item. Use deterministic clock fixtures for boundary dates, not a changed Production clock.
- [ ] In a tailnet browser edit facts, pin/unpin, rename identity and exercise marker controls. Raw save adds no `!!!`; accepting `??? ~~~` removes only `???`; removing tentative status and adding authority are separate. `xxx` wins and `???`/`~~~` stay hidden even beside `!!!`. Verify the next voice conversation uses the correction and excludes rejected/hidden content.
- [ ] Use two tabs/concurrent voice edits to prove revision conflict with submitted proposal retained. For uncertain writes, wait/reload before retry; verify current result rather than duplicating a mutation. Confirm managed progress cannot become a model/raw-memory writer; use `/progress` from step 9 instead.
- [ ] On disposable copies demonstrate confirmed/cancelled record/domain resets, safe unaffected reads and initialized-state-loss refusal. Use explicit repairs, never deletion/recreation as a “repair.” Habit repair on Amsterdam date D excludes domain-wide evidence **before D**; normal record/domain resets exclude evidence **through the reset date**. Note repair is Store/Worker API-only, needs externally known historical allocation high-water and loses old call-dedup history; do not infer it from surviving notes or resubmit old requests. If reliable recovery evidence is unavailable, keep affected writes blocked.

**Pass:** model compliance is observed, not assumed from prompts, and caregiver edits/uncertainty cannot silently lose or fabricate data. Link automated low-level storage/failure regressions instead of damaging Production.

### 13. Run the supervised pilot and qualify nightly/real-user learning

**Owner:** operator, user with caregiver, agent-assisted review. **Issues:** #79–#87, #90, #93.

- [ ] After operator safety/acoustic gates, explain wake, cues, explicit resume and outage/repetition behavior without requiring shell knowledge. Ask the user to try normal Dutch conversation, short Stop during a model reply, book selection/navigation, Trouw/NRC, music choice/volume, a personal fact/preference and a note. Use their usual position/room/background conditions and confirm voice, speed, level and feedback are comfortable.
- [ ] Agree participants' audio-recording consent and the initial diagnostic period before enabling **Gesprekken** for the pilot. Review an actual authorized interaction and linked text, including mic-only attempted interruptions; ensure recording off stops new capture while old files remain inspectable. Disabling text/learning is not the audio switch. Plan removal/expiry of private downloaded copies and backups separately.
- [ ] Observe confusion, missed/false wakes, interruption overlap, wrong source/narrator, fabricated recall, surprising learning or resume. This is a **supervised pilot**, not unattended release. Obtain approved logs for the review below; fix issues and repeat affected gates. Do not use the user as the first stress/fault tester.
- [ ] In the real panel edit the mission; verify next run uses it, stale-tab save conflicts preserve the proposal, and code-owned permissions/thresholds remain immutable. An invalid mission reports its own failure rather than disabling unrelated memory/voice. The configured mission is **shared between instances**: back up and restore/finalize Testing edits before Production promotion.
- [ ] Start one manual analysis: response is prompt, simultaneous request is busy, later serial same-day rerun is allowed without double-counting or consuming scheduled-date deduplication. Verify output topics/evidence and the frozen source window, not just HTTP 202. Initial extraction admission requires ten distinct completed user turns across at least three source dates; a correct insufficient-evidence skip is not an extraction-quality pass.
- [ ] Leave Testing through **03:00 Europe/Amsterdam** with approved SSD logs: one scheduled run or correctly reported skip, truthful last attempt/success/outcome, deduplication and bounded shutdown. Verify diagnostic opt-out disables extraction but not safe memory/voice; basic operational logs remain available. Keep DST, one late catch-up and missed-night handling in deterministic clock tests rather than changing the Pi clock.
- [ ] Use current automated replay/failure fixtures for interrupted multi-topic publication, replay floors, candidate conflicts, inherited proposals, nested markers, prompted-only non-promotion, promotion after ≥3 distinct dates including ≥1 unprompted, protected-safe >60-day tentative expiry and low-evidence housekeeping. Do not manufacture actual user evidence or count generated suggestions/tool arguments as consent.
- [ ] Verify a persistent three-completed-failure alert, healthy skips neither clearing nor incrementing it, successful-run clearing, and restart persistence using an isolated runner fault harness if necessary. Do not make three paid failing calls or edit a status file to pretend the runner was exercised.
- [ ] Review nonpublishing extraction from **administrator-selected approved real user conversations**, current mission and matching isolated memory/state copies. Existing approved dated logs may be reused with provenance. Build a private expected-candidate/rejection sheet; compare quotes, nouns/conditions, prompted yes/no, paraphrases/new keys and cross-topic protected contradictions with what was actually said and rendered. Consent to subscriber TTS is not blanket consent to upload diagnostic logs.
- [ ] Use the existing `task test-habit-analysis` harness with `--log-dir`, `--memory-root`, `--memory-state-dir`, `--mission`, `--since`, `--until` and `--current-date` pointing to the selected private copies/dates. `--until` is exclusive; evaluation date is not evidence. Inspect reconstruction loss, candidates/rejections and dry-run merge, and verify `published:false`. Store construction may initialize/secure its isolated roots even though the harness does not publish.
- [ ] Review sensitive/inferred/inherited proposals, unwanted omissions/false positives, rejection/authority and natural recall of an accepted eligible habit. Semantic classification is best-effort: intact render provenance is necessary, not proof of hearing/endorsement. Synthetic results or a ServerError do not pass this review. Fix unsafe semantic behavior before release; do not quietly omit R1 learning.
- [ ] Record current prompt inclusion/size and assembly/lookup measurements on representative memory, retaining historical baseline limits without inventing a latency target.

**Pass:** comfortable supervised use, working scheduler/control/failure semantics and reviewed real-user-log quality with explicit limits. A synthetic three-date test is not evidence of three days of actual user behavior; a live skip proves scheduling/admission, not semantic quality.

### 14. Qualify supervision, restore/rollback and deployment recovery

**Owner:** operator. **Issues:** #76, #79, #81, #82, #84, #86, #87, #91, #94.

- [ ] In Testing, exercise SIGINT/SIGTERM, an intentional process crash and safe startup/cleanup failure. Audio/tasks/SDK/sinks close boundedly, primary failures remain visible, no competing process keeps devices, and content restores paused at the exact durable source checkpoint.
- [ ] Through the actual panel confirm restart once; cancel once; test stale/duplicate form. Accepted is not completed. Verify a **new process instance plus correct version** on return, old cursors/forms invalidated, safe state and no autoplay. Test failed/no replacement remains honestly uncertain.
- [ ] Check the installed tracked template, not old prose: `Type=exec`, `Restart=always`, 5-second backoff, five-start/60-second limit, no watchdog, SSD mount ordering and least writable paths. Exercise controlled invalid Testing startup/backoff without a paid/API retry loop. Prove the shared lock rejects a second instance without restart thrash; do not deliberately let two processes play.
- [ ] Under the real service sandbox save mission/memory, persist progress/diagnostics and restart. Attempt forbidden paths using safe tests. Missing/late SSD never creates SD data; missing/deferred tailnet never exposes a public panel.
- [ ] Restore the private backup into isolated Testing and prove identities, hidden markers, replay protection, note high-water, canonical history, paused plans and annotations survive. Rehearse rollback with a compatible old code/state/config set; do not blindly open newer state with an older binary or overwrite/merge failed SQLite in place.
- [ ] Inspect supply/USB/thermal/undervoltage behavior during representative combined loads and boots, distinguishing new faults from historical sticky flags. No new power/USB/audio failures. Ordinary hardware/filesystem risk remains: no UPS or guaranteed safe hard power loss is shipped.
- [ ] Close the **usage/cost gate**, collecting evidence throughout the trials: actual Live/TTS usage for representative conversation and both paper-generation flows, generated versus cached playback and retries, available billing reconciliation and a stated expected daily workload extrapolation. Unknown prices/server revisions stay unknown; token counts alone are not measured billing. Record acceptable spending before unattended release; prior authorization is not a cost measurement.

**Pass:** real installed supervision and a demonstrated recovery path. Unit parsing alone is not acceptance.

### 15. Reconcile sign-off and promote the same candidate

**Owner:** operator, with user/caregiver acceptance from step 13. **Issues:** #67–#94 final sign-off.

- [ ] Review every owner issue and evidence link; all mandatory gates must PASS or have an explicit user-approved contract change. BLOCKED/NOT RUN is not approval. Keep existing implementation completions distinct from remaining physical work.
- [ ] Use the runbook to stop/disable Testing and promote **the same qualified commit, environment/template/models/voices/audio configuration** to Production. Do not copy experimental Testing memory/history into Production. Use approved clean Production data or compatible existing Production state.
- [ ] With caregiver present, perform brief Production smoke: wake/continuous command, reply/cues, short Stop, book and both papers, music route/level, explicit resume, tailnet panel and correct version/private roots. Confirm approved diagnostic/learning profile, no idle upload and paused restart behavior. Source/account cache differences must work, not be assumed from Testing.
- [ ] Verify a clean boot with SSD available, **only Production enabled**, one process/device owner and reachable expected services. Leave private backup/rollback instructions and operator contact available. Handover plainly excludes offline commands, physical controls/headphone routing, phone/radio/agenda/UPS and other later/postponed features.

**Release only when:** the user/caregiver accepts ordinary operation, all owner evidence is reconciled, and the operator records the exact promoted version and rollback location. If anything above remains blocked, retain Testing/supervised use and do not call it the first user release.

## Traceability: every R1 owner has a gate

| Issue | Acceptance subject | Steps |
| --- | --- | --- |
| [#68](https://github.com/rbrtrbrt/jaapje/issues/68) | Audio/session foundations and cues | 2, 3, 6, 7 |
| [#69](https://github.com/rbrtrbrt/jaapje/issues/69) | Local activation, lifecycle, focus | 6, 8, 10 |
| [#70](https://github.com/rbrtrbrt/jaapje/issues/70) | Grace, suspension, probes, feedback | 10 |
| [#71](https://github.com/rbrtrbrt/jaapje/issues/71) | Conversation interruption/AEC | 7 |
| [#72](https://github.com/rbrtrbrt/jaapje/issues/72) | Actual idle/reading/music qualification | 8, 10 |
| [#73](https://github.com/rbrtrbrt/jaapje/issues/73) | Shared provider/jobs/history | 4, 6, 9 |
| [#74](https://github.com/rbrtrbrt/jaapje/issues/74) | Personal DAISY books/navigation | 4, 5, 9 |
| [#75](https://github.com/rbrtrbrt/jaapje/issues/75) | Exact daily EKT/newspaper TTS | 4, 5, 9 |
| [#76](https://github.com/rbrtrbrt/jaapje/issues/76) | Retention/eviction/crash recovery | 9, 14 |
| [#77](https://github.com/rbrtrbrt/jaapje/issues/77) | Real tagged music catalog/selection | 5, 8 |
| [#78](https://github.com/rbrtrbrt/jaapje/issues/78) | Real hi-fi/queue/level/gapless | 5, 6, 8 |
| [#79](https://github.com/rbrtrbrt/jaapje/issues/79) | Safe memory storage/initialization | 3, 12, 14 |
| [#80](https://github.com/rbrtrbrt/jaapje/issues/80) | Preferences/personality/speech level | 5, 12 |
| [#81](https://github.com/rbrtrbrt/jaapje/issues/81) | People/attributes/rename/pin safety | 12, 14 |
| [#82](https://github.com/rbrtrbrt/jaapje/issues/82) | Explicit dated notes/allocation state | 3, 12, 14 |
| [#83](https://github.com/rbrtrbrt/jaapje/issues/83) | Provider-authoritative progress/corrections | 9, 12 |
| [#84](https://github.com/rbrtrbrt/jaapje/issues/84) | SSD diagnostic evidence/provenance | 3, 13, 14 |
| [#85](https://github.com/rbrtrbrt/jaapje/issues/85) | Extraction/model evidence classification | 13 |
| [#86](https://github.com/rbrtrbrt/jaapje/issues/86) | Deterministic merge/protection/replay | 12, 13 |
| [#87](https://github.com/rbrtrbrt/jaapje/issues/87) | Nightly/manual scheduling/state/supervision | 13, 14 |
| [#88](https://github.com/rbrtrbrt/jaapje/issues/88) | Tailnet/security/logs/resource comparison | 11 |
| [#89](https://github.com/rbrtrbrt/jaapje/issues/89) | Browser memory/preferences/corrections | 9, 12 |
| [#90](https://github.com/rbrtrbrt/jaapje/issues/90) | Mission/manual analysis/alerts | 13 |
| [#91](https://github.com/rbrtrbrt/jaapje/issues/91) | Confirmed supervised restart | 14 |
| [#92](https://github.com/rbrtrbrt/jaapje/issues/92) | Explicit bounded audio diagnostics | 5, 10, 11 |
| [#93](https://github.com/rbrtrbrt/jaapje/issues/93) | Integration/evidence/documentation | 1, 2, 12, 13, 15 |
| [#94](https://github.com/rbrtrbrt/jaapje/issues/94) | Storage/service/configuration/cost/deployment | 1–4, 10, 11, 14, 15 |
