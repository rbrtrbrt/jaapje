# R1 memory, runtime and administration evidence (#93)

This is the integration evidence ledger, not a declaration that R1 is acoustically qualified. Current authority is [#67](https://github.com/rbrtrbrt/jaapje/issues/67) and owner issues #68–#94. Full memory/habits and memory/preferences/mission administration are R1; older “later release” descriptions do not narrow them.

For the ordered operator/user gates before first handover, use the [R1 first-release acceptance plan](r1-first-release-plan.md). It is a draft checklist, not evidence that those tests have run.

The cached detector results below are historical. The streaming LiveKit WakeWord 2
candidate uses “Jo Jaapje” at `0.80`; the ten name-only recordings are now
**negative** examples. Earlier passes do not qualify this model or its announcements.

## Working release: 2026-11-16

Implementation continues on uppercase branch `R1` in `/home/robert/jaapje-r1`, not installed over the user's existing checkout. Hardware: Raspberry Pi 4, arm64 Linux, XVF3800 enumerated, SSD mounted at `/mnt/ssd`; ALSA also reports a USB Composite Device, which is not independently verified here as an audible PCM2704 route. No live microphone recording, speaker playback, reboot, physical USB replug or service installation was performed by this implementation session.

Historical evidence below is retained with its scope. Unfinished integration, mock-output tests and source discovery are never promoted to current physical acceptance. No owner issue should close solely because its historical component tests passed.

### Current implementation evidence

| Component | Build/evidence | Scope and limit |
| --- | --- | --- |
| Merged memory/admin baseline | `da2f570`, merged published `addin-memory` through `9b280b9` with `main` | Merge worker reported 1,027 pytest passes, ruff success and zero pyright errors; baseline only, before current-contract deltas |
| Music vocabulary | `b206796`, incorporates published `music-playback` documentation | Vocabulary/privacy rationale, not music playback |
| Host arbitration/outage/assets | `a0e31da`; component worker reported 61 focused cases, ruff/pyright clean | Start fencing, grace/probe/announcement policy; runtime wiring and actual acoustic timing are separate |
| Stored-CD catalog | `aabb719`; catalog worker reported 69 focused cases, ruff/pyright clean | Synthetic FLAC/MP3/M4A-AAC tags, selections and durable emission-fed recency; no real administrator library or physical hi-fi output |
| Supervisor template | `deploy/jaapje@.service`; `systemd-analyze verify` exited 0 | Actual systemd parser accepted the unit; not installed or started, so sandbox/start/restart/mount-failure behavior is not a deployed pass |
| Passend Lezen source/core/local reading | Reviewed source fixes `464e54a`; subsequent core/player/authentication regressions exercised | Complete local artifacts, source identities, mutation uncertainty, cancellation, access revocation and render-derived checkpoints; real personal DAISY delivery remains blocked by upstream preparation failures |
| Activation and process composition | Local capture, one Live per wake, content/settings/progress/admin assembly, reviewed failure regressions | No automatic replay; closing-cue/capture/cleanup failures fence starts; no actual acoustic/continuous-use qualification |
| Memory/learning | Store worker reported 474 focused cases; chapter/order suite 52; parent projection adapter 11 | State-loss markers, explicit repairs, provider-only managed fields and real-worker result handling; selected real-user-log semantic quality remains unverified |
| Administration | Actual Chromium with temporary fake canonical callbacks, plus hermetic security/concurrency regressions | New progress UI showed successful revision update and retained stale proposal/conflict; no deployed tailnet, real restart or audible diagnostics |
| Actual Live declaration setup | `gemini-3.8-live`, SDK `2.18.0`, all 23 declarations accepted; both client handles closed | Bounded setup only; no microphone/user-content/tool requests, playback or billing measurement |
| Cached wake harness | All parity/reset/latency/recorded-clip checks passed; 10/10 wake clips, zero false positives over 125 TV frames | Existing recordings, not live recall/soak; median full 387.0 ms, cached 54.7 ms under concurrent check workload |
| Current selective-context measurement | Synthetic 73-record fixture: 36 people (6 pinned), 24 notes, one canonical book and 12 fixed topics; memory section 12,359 characters | Worker context median 22.900 ms over 20 samples; lookup 2.994 ms over 50; verified pinned inclusion, unpinned omission/on-demand read and provider-current book; not a full-system token count or cost claim |
| R1 foundation checks at `45a08c3cb3` | `task lint`, `task typecheck`, `task test`: all passed; **1,902 pytest cases**, 305.99 s, two dependency/intentional-fixture warnings | Before the voice-policy follow-up; strict pyright zero errors/warnings; physical audio checks deliberately not run |
| Voice-policy follow-up | Actual microphone-free Live setup accepted explicit Charon; all five announcements regenerated once with exact `gemini-3.8-flash-tts`/Charon | Five completed HTTP 200 responses, 97 input tokens and 628 audio output tokens reported; no playback/listening or billed-cost claim |
| Voice-policy verification | **172 focused tests passed**, focused Ruff clean and strict Pyright zero errors/warnings | Includes the final deferred-resume fix; production factory with synthetic source/narrator ports emitted Trouw/Kore and NRC/Sulafat requests; real startup parsing loaded all three private authorizations; no subscriber-text upload, playback or deployment |

Voice-policy review caught an old-voice deferred-resume exception escaping the
production host. Reader admission now refuses incompatible voices before committing
a start or consuming queued content, keeps actual-start authorization, and the host
adapter translates only known provider failures into a failed start. Actual-host
regressions cover early refusal and policy/access changes during deferral; unexpected
internal faults remain visible. The final scoped reviewer found no remaining findings
and checked that test names match their observable playback/history/queue assertions.

**Test-first process limit:** initial host/catalog workers drafted implementation before tests despite the requested TDD order. Host worker reported six deliberate mutation probes. Neither those probes nor later passing tests establish historical red-before-green. Subsequent changes require a failing behavioral test before the corresponding implementation. Reviews must inspect test assertions as well as production code; names alone are not coverage.

Reviews covered production and tests. Corrected misleading tests included alias-based playback-state comparison, missing hi-fi tone assertions, fake player callbacks hiding reentrant completion, fake checkpoint cadence hiding >5 s replay, and fake memory-result status hiding the real `ProjectionResult` contract. The integrated suite also exposed a same-basename provider collection collision; the new provider test package is explicitly namespaced.

The final scoped reviewer found no remaining hard findings in the last shared-settings authorization/revision-guard delta and its tests. This is review evidence, not a guarantee of absence of defects. Actual Live/TTS workload usage and billed-cost extrapolation remain #94 acceptance: the declaration handshake and synthetic prompt measurement do not establish them.

### Branch reuse and cutover

| Owner issues | Relevant existing branches/artifacts | Integration decision |
| --- | --- | --- |
| #68–#72 | `main`, `transplant-aec-poc`, wake/spike branches and recorded fixtures | Preserve capture/gate/cue/preflight/convergence foundations; use streaming wake detection and explicit activation, not historical acoustic acceptance |
| #73–#76 | `main` Passend Lezen recon/schema; standalone NRC from the source-control lineage | Use authenticated Passend Lezen contracts and authorized reader; retain NRC separately without an R1 fallback |
| #77–#78 | `music-playback` at `09966c6` | Reuse published vocabulary/privacy/specification; no existing player delivery was claimed by that branch |
| #79–#87 | `addin-memory` through `9b280b9`, merged by `da2f570` | Reuse tested store/learning substrate, then migrate authority, state-loss and current-contract behavior; remove legacy voice progress writers |
| #88–#92 | Existing memory/admin implementation and main audio lifecycle | Reuse the panel thread/security/worker design; add actual runtime ports rather than a second service |
| #93–#94 | Published runbooks/ADRs, `main`, `website-control` operational context | Reconcile current R1 boundaries and private roots; no checkout/service/device changes on the user's deployed instance |

The branch ref inventory was checked again before delivery. Integration uses the separate `r1` worktree; the user's existing checkout and uncommitted files were left untouched.

### External effects and privacy

The account was used for real authenticated source verification, not just fixtures. Exactly one narrated title was borrowed and subsequently returned; the source worker reported read-after-write confirmation and a final shelf matching its initial two loans. The initial worker made seven `createZip` preparation probes with HTTP 500/no completion; cancellation of another worker's in-flight preparation leaves a possible eighth dispatch/outcome unknown. No complete personal ZIP/download was observed. Quota/charge effects are not known: do not blindly retry preparation. A denied unauthenticated empty-body wish probe was also attempted by the predecessor despite the no-live-wish-mutation instruction; it returned HTTP 400/access denied, not evidence of a successful wish mutation.

The source worker observed fresh authoritative latest-edition discovery for both daily EKT publications and complete typed extraction of one article from each on 2026-11-16. This is source-worker evidence, not newspaper TTS, private-text external-processing consent, narrated-book delivery or repeated-day reliability. Real EKT bodies use encryption in the authorized Dedicon reader. Python decryption/key reverse-engineering is deliberately not implemented: headless authorized-reader rendering is the selected acquisition route.

Private article bodies, cookies, credentials, downloaded content and capability URLs must not appear in this ledger, test fixtures, public issue comments or health. Any generated narration must have the required source rights, external-processing permission and spending authorization. Synthetic announcement-generation permission is not blanket permission to upload private subscriber articles.

## Current ownership and invariants

- **Model-callable memory surface:** exactly `readMemory` plus five domain mutations: `setPersonFact`, `setPreference`, `setPersonality`, `addNote`, `removeNote`. `recordHabit` stays internal. Old `updateBookProgress`/`setNewspaperProgress` interfaces are removed rather than retained as aliases.
- **Memory layout:** per-person/per-book/per-note Markdown records, fixed preference/habit topics, root `person-attributes.md` and `newspapers.md`. Dutch content, English structural keys. Operational Markdown state is separately configured and excluded from filename discovery. ADR-0001 remains the substrate decision; ADR-0002 remains the deliberate rich-diagnostics privacy rationale.
- **Progress:** provider canonical history/checkpoints own exact book/edition/article/artifact/source/narration identities. Memory consumes trusted ordered snapshots; title/date/filename timestamps and raw annotations never select authority. Backward seeks require newer revisions, not invented forward-only progress. Projection loss does not erase canonical history.
- **Preferences:** explicit preferences precede habits/defaults; pinning changes visibility only. Fresh gezellig/Trouw defaults are not fictional explicit preferences. Reading speeds must be supported finite 0.5–2.0; existing unsupported settings require correction. Shared XVF speech/reading level is separate from the canonical music attenuation store.
- **Notes and learning state:** initialized allocation/dedup/replay/status loss must refuse affected writes/publication until explicit repair. Reads and unrelated services continue. Deleting note files does not release IDs; resetting habits does not authorize replay under another key/topic.
- **Learning:** the existing SSD diagnostic transcript writer is the sole learning input, not an additional recorder. Schema 3 adds conservative `render_end` evidence while retaining v1/v2 readability. Generated text and correlated tool calls are not independent user evidence or physical-hearing proof. Missing/interrupted/gapped/unknown render evidence cannot establish prompted-answer provenance.
- **Habit lifecycle:** nested sigils are parsed consistently; `xxx` wins; `???`/`~~~` remain hidden even beside `!!!`. Raw save preserves sigils. Explicit accept removes only `???`, leaves `~~~` and adds no authority. Promotion needs three distinct source dates including independent unprompted evidence. Low-evidence nights may do protected-safe >60-day tentative expiry and durable floor housekeeping, not extraction-derived publication.
- **Schedule:** once-per-Amsterdam-date 03:00 scheduling is separate from allowed serialized same-day manual runs. Whole completed user turns and frozen cutoffs govern windows. Busy admission is not a consumed scheduled date. Healthy skips neither increment nor erase consecutive-failure alerts.
- **Host/output:** one process owns exclusive content focus and activation generations. Wake pauses content before cloud work. SDK cleanup cannot drain/clear newly authorized local content. Recovery restores availability only; background jobs, reconnect, restart and unrelated questions never authorize playback or replay tool effects.

## Integration evidence still required

For each scenario record date, exact build/configuration, observed result, failure evidence and limits. A deterministic fixture result and an observed Live/browser result are different rows, not interchangeable passes.

| Owner | Required integrated observation | Current evidence limit |
| --- | --- | --- |
| #79–#82 | Fresh selective context; unpinned settings; ambiguity/absence; people rename/pin; dated note creation/removal; no ID reuse after loss/restart | Component/reconnect fakes do not prove model recall, Dutch ASR or real caregiver behavior |
| #80/#89 | Voice and validated browser preferences affect actual speech/reading consumers; music level unchanged; legacy unsupported speed explained before start | Stored values alone are not evidence of applied output level or speed |
| #83/#73–#75 | Real provider snapshot → backward seek/correction → newer projection → next-connection exact summary; cache/projection deletion preserves authority and annotations | Legacy model-written progress tests cannot satisfy this contract |
| #84/#85 | Spoken tool-call ledger plus intact actual render provenance; selected real-user-log extraction; conservative gaps/prompted evidence | Synthetic success or a provider ServerError is not real-user semantic acceptance |
| #86/#87/#90 | Replay-safe repeated manual runs, low-evidence housekeeping, reset/repair floors, partial/uncertain outcomes, persistent failure alerts and bounded shutdown | Natural-language contradiction/proposal classification remains best-effort; it must not be described as deterministic semantic protection |
| #88–#92 | Real tailnet browser edits/status/logs/manual-run/restart/diagnostics while deployed content/conversation/suspension are exercised | Local/headless browser and fake outputs do not prove tailnet reachability, sound or restarted production state |
| #69/#70 | Actual local-listening/activation/command/cue/multiturn/end/content-start/outage/probe flow, observed connections and mic sends | Streaming wake model gives no keyword endpoint; boundary-ambiguous/overflow capture must refuse upload and request repetition; cue-overlap speech remains unqualified |
| #94 | Actual SSD/device binding, fail-closed preflight, mount failures, sandboxed signals/restart and paused exact restore | Unit parser acceptance is not a service lifecycle trial |

### Single owners for physical/resource qualification

Do not duplicate their checklists here or retrospectively close them:

- [#71 — conversation barge-in/AEC](https://github.com/rbrtrbrt/jaapje/issues/71): separate short-Stop/long-phrase physical-stop timing, sustained audible no-false-interruption trial, residual echo and cold-boot/replug reproducibility.
- [#72 — idle/reading/music wake lifecycle](https://github.com/rbrtrbrt/jaapje/issues/72): actual idle, narrated book, both daily papers and external-hi-fi duration/attempt/latency gates, one music qualification run reused by #78.
- [#88 — actual-Pi concurrent admin resources](https://github.com/rbrtrbrt/jaapje/issues/88): matched disabled/idle-versus-browsing process CPU/RAM, event-loop lag, capture/playback faults and responsiveness. Simulated request load is historical only; do not invent passing budgets.
- #78 separately proves stereo/sample continuity and codec priming handling. Listening to a tone does not prove gaplessness, channel separation or AEC.

All physical recording/playback/conversation trials require the present user's fresh explicit approval. During AFK implementation, no hardware acceptance box is checked.

## Historical measurements retained, not rerun

| Date/source | Observation | Limit |
| --- | --- | --- |
| 2026-10-19, #44 | 71 records, about 10.5k prompt characters, about 2.6k estimated tokens; median context assembly 4.4 ms and worker lookup 0.7 ms | Historical branch workload and character-based estimate, not current token count or Live compliance |
| 2026-10-20, `addin-memory`/#57 | 72 records, 14,154-character memory section; 15,090-character full instruction; median assembly 14–16 ms, worker assembly 15–16 ms, lookup 0.8–1.8 ms | Temporary synthetic fixture, not the current provider-authority prompt or a network round trip |
| 2026-10-20, #54/#56 | Simulated high-request-load panel tests and temporary localhost Chromium edits/mission controls | No real-Pi matched voice/content workload or tailnet acceptance |
| 2026-10-20/#32 and 2026-10-21/#31 | Small synthetic real-Gemini extraction runs; one tuning rerun failed with ServerError | No current-mission selected real-user-log semantic pass; no broad guarantee for sensitive/inferred/prompted flags |
| 2026-10-17–19, #33–#39 | Capture/cleanup/model/prebuffer/cue/convergence component and supervised-session evidence | Preserved historical work, not new activation/outage/provider-owner qualification |

Current prompt inclusion/size/assembly/lookup must be measured on representative records after integration, with actual build and workload. Do not carry these numbers forward as a new measurement.

## Operator setup and repair boundaries

Use [DEPLOYMENT.md](../DEPLOYMENT.md) for the shared Testing/Production unit, explicit private SSD roots, read-only AEC preflight, secret sources, update/rollback and physical-trial prerequisites. Before changing memory/state, stop or coordinate with the single writer and take a private consistent backup. External non-cooperating SSH editors are not transactional; use the documented advisory lock and revision checks.

Habit-state repair deliberately floors the whole domain so old evidence cannot resurrect conclusions under a different identity. It does not invent past success or coverage. Lost high-water identity information cannot be reconstructed from deleted files; retain intact operational state/backups. Provider correction operations, remote lending mutations, local artifact deletion and history forgetting remain separate actions.

### User decisions and explanations

The user has accepted the conservative recommendations below, requested a male
Jaapje voice with a different newspaper narrator, and confirmed that all three
authorization-gate permissions have been obtained. Delivery remains on branch `R1`,
not installed/promoted. Permission is not evidence of acoustic or semantic qualification.

| Question | Implemented/provisional choice | User response |
| --- | --- | --- |
| Keep direct NRC tools out of R1 voice? | Standalone CLI/library remains; no daily-paper fallback | Confirmed: yes |
| Keep the authorized Chromium reader rather than reverse-engineering EKT decryption? | Use the authorized reader | Confirmed: yes |
| Keep the bundled announcement wording/voice? | Dutch announcements and conversation use Tova; Trouw uses Kore, NRC uses Sulafat | Tova supersedes the earlier Charon choice. Recheck Dutch speech and distinguishable voices on device. |
| Honour a pending start after failed/lost activation? | Drop the start; require a fresh explicit request | Confirmed: recommendation accepted |
| Run bounded availability probes during grace as well as suspension? | 5 s exponential interval to 60 s, 15 s timeout; no standing Live session | Confirmed: ok |
| Repair lost habit state with a domain-wide replay floor? | Do not reconstruct discarded history or recount old evidence | Confirmed: recommendation accepted |
| Accept the current wake boundary limit pending physical qualification? | Bounded known-start silence-delimited utterance; uncertain/overflow/cue-overlap capture requests repetition | Confirmed: conservative behavior accepted; physical qualification remains open |
| Enable book-download terms, continuing offline rights and private-text Gemini narration/spending? | Enable all three gates in private R1 configuration | Confirmed: all permissions obtained; generic code defaults remain fail-closed |
| Investigate upstream personal-DAISY preparation failures? | Investigate using known account/operation evidence and provider support, without blind quota-consuming retries | Confirmed: yes; no further account operations performed for this clarification |
| Accept model-governed proposal/prompted-evidence classification for further evaluation? | Best-effort classification, deterministic checks on supplied evidence/flags; real-user-log review remains open | Confirmed: recommendation accepted for further evaluation, not a semantic-quality pass |
| Install/promote and run physical/tailnet gates now? | Arrange a present-user maintenance/qualification window first | Confirmed: agreed; no deployment now |
| Persist GPT-only agent routing for future sessions? | Do not save session-local settings | Confirmed: no; no global settings changed |

#### Announcement inspection

The exact text is `TEXT` in `src/jaapje/announcements.py`; the recordings are
`assets/announcements/{grace,connection_lost,connection_restored,clarify,repeat,music_incomplete}.wav`.
Audition the exact candidate's recordings on the intended device/output with the
user present. Check that `connection_restored.wav` and `repeat.wav` both say
“Jo Jaapje” and neither activates the listener, including after playback ends.

Jaapje's Live conversation and prerecorded announcements use **Tova**
(`en-us-tova`). The earlier Charon evidence does not qualify Tova.
Trouw TTS uses **Kore**, NRC uses **Sulafat**; the canonical publication fixes the
narrator, distinct from both Jaapje and the other paper. Conflicting explicit voice
requests and stale cached/restored newspaper voices are refused rather than played
or silently substituted. Recorded audiobooks retain their source narrator. Google's
[extended voice library](https://aistudio.google.com/docs/speech-generation#voice-library)
lists Tova as female and US English; check her Dutch pronunciation in conversation
and announcements. The WAVs play locally without regeneration
or internet; acoustic preference/route confirmation remains a present-user task.

#### Deferred starts after failure

“Read my book” can authorize a start that waits until the function response,
closing cue and SDK cleanup finish. If that interaction fails instead, its pending
start is fenced: content must not begin unexpectedly after a disconnected or
incompletely closed conversation. This trades an extra explicit request for safer
failure behavior. It is not a rollback of already committed lending/download effects;
those retain their own history and uncertainty/reconciliation rules.

#### Habit replay floor

Habit operational state records already-counted evidence, identities and reset/deletion
floors. If it is lost, old logs cannot safely reconstruct what was previously rejected,
removed or counted. A healthy matching backup is preferable. Explicit repair otherwise
preserves surviving habit text and establishes a floor for **all habit topics**: when
repair uses local date D, evidence dated before D cannot count again. New evidence can
still establish habits. This does not reset people, preferences, notes or playback history.
The cost is discarding otherwise useful pre-repair observations to prevent resurrection
or double-counting under a different topic/key.

#### Wake boundary limitation

The streaming model reports detection of “Jo Jaapje”, not the exact phrase endpoint.
For a continuous “Jo Jaapje, lees mijn boek”, the runtime retains the locally bounded
utterance including the keyword when its beginning is known. The opening cue
acknowledges local detection; speech through it is retained with tone filtering.
An ambiguous start discards the original input and invites a fresh reply without
a second wake. Capture gaps or overflow still require a new activation. Exact
post-keyword-only upload and reliable speech-through-cue handling are not established.
These are product/privacy/usability limitations, not additional acceptance granted
by passing recorded-clip tests.

#### Three authorization gates

- `JAAPJE_PL_DOWNLOAD_CONDITIONS_ACCEPTED`: an operator assertion that the applicable
  account download terms were actually accepted; credentials do not establish this.
- `JAAPJE_PL_OFFLINE_AUTHORIZED`: an operator assertion that the source rights permit
  the intended retained local/offline use; cached bytes are not proof of continuing access.
- `JAAPJE_TTS_AUTHORIZED`: permission for subscriber article text to leave the Pi for
  Gemini narration, including the resulting API spending, subject to verified source rights.

These are conservative implementation gates, **not findings that Passend Lezen forbids
these uses** or independent legal verification of its terms. The user has now explicitly
confirmed the relevant source rights, text-processing permission and API spending.
All three are enabled in the private, gitignored `/home/robert/jaapje-r1/.env` (0600),
without editing the user's original checkout or installing a service. Code and
`.env.example` retain false defaults for an unapproved/new deployment; the operator's
approved values must be transferred to the private service environment during promotion.
Existing bundled announcements are not regenerated when played.

#### Best-effort learning classification

The extraction model decides whether an observation is sensitive/inferred, whether it
should be a `???` proposal and whether a “ja/nee” answers Jaapje's own suggestion.
Code can enforce markers, source/date counts, cited evidence and replay floors, but
cannot reliably detect a semantic classification the model omitted. Example:
“Lees je meestal 's ochtends?” followed by “ja” is prompted evidence, not an independent
unprompted observation. Promotion requires three distinct source dates including
independent unprompted evidence; missing model flags can still undermine that distinction.
An intact render record supports timing/provenance, not proof the user heard or understood
the suggestion. Real-user-log review remains necessary before claiming learning quality.

Admin repair/restart/audio requests require explicit administrator action through the common tailnet/same-origin gate. A restart request is accepted before cleanup; only a verified new process instance proves it returned. A rendered diagnostic signal is runtime evidence, not proof a person heard it or the final acoustic gate passed.

## Optional caregiver conversation recording (#117)

Implemented on uppercase `R1`, separate from the deployed checkout. The persistent
**Gesprekken** switch starts off; enabling applies from the next activation and disabling
immediately fences new audio while retaining old recordings. Default audio policy:
14 days/20 GiB and two-hour interaction limit, private SSD only. The archive captures
processed mic before the playback gate plus final post-gain HAL speech/cues, not idle-room
audio or generated-but-unplayed model replies. A missed wake that opens no activation
cannot be diagnosed from an audio recording. Canonical JSONL remains the sole text and
habit-learning recorder, with independent retention/opt-in.

Tests were written before implementation and failing public storage/HTTP/HAL/activation/CLI
tracers were observed. Independent reviewers inspected implementation and test names/
assertions. Added regression fixes cover next-activation consent, jittered live-before-
preroll ordering, durable active/finalized transcript bindings, inactive retention,
bounded directory discovery and expiring cursor cleanup, hardware-loss metadata,
explicit media Origin refusal and descriptor closure on validation failure/disconnect.

An isolated managed-Chromium session used real archive/text/panel modules with synthetic
text/PCM only: saved on then off, inspected linked actor/time/generated-not-heard and
interrupted evidence, opened readable speech with technical records in closed details,
decoded a one-second stereo WAV through native controls without autoplay, and downloaded
64,044 bytes. The browser was muted; no HAL/native device or real conversation ran.
Preview, generated data and download were removed.

The tracked supervisor's new flags passed `systemd-analyze verify`; 19 deployment Bash
blocks passed syntax-only parsing. This does not establish installed startup, consent,
actual SSD throughput/audio coexistence, acoustic timing or tailnet isolation. The
[first-release plan](r1-first-release-plan.md) now includes recording-enabled/disabled
resource comparison and caregiver/user recording review before handover. Recordings,
downloads and transcripts remain sensitive; backups/downloads are outside app retention.

Cached-wake harness under concurrent full-suite/strict-typecheck load: exact parity/reset,
10/10 recorded wake clips at 0.4 and zero false positives over 125 TV frames passed;
latency failed its <80-ms target (124.1 ms cached, 668.9 ms full). This is a failed
loaded measurement, not a release pass or proof recording caused a detector regression.
Keep it distinct from any subsequent isolated run and from actual recording-enabled
device qualification. Ruff passed; the first final typecheck attempt timed out under
concurrent load and supplies no typing-pass claim.

Final feature verification: **57 focused tests passed** (one SDK deprecation warning);
repository Ruff passed, strict Pyright reported **0 errors/0 warnings**, and the final
test-only correction passed focused Ruff. Full hermetic run: **2,003 passed /1 failed**,
two warnings, 488.66 seconds. Its one failure was the new late-binding test assuming
an asynchronous inode-checked metadata read could never be temporarily unavailable.
The test now waits for the exact published identity without treating unavailability
as success, proves a separate recording is unchanged, and always closes its resources.
All 57 feature cases then passed; the full suite was not rerun after this test-only fix.
No physical `task test-audio`/`task check` was run unattended.

Subsequent isolated cached-wake harness: **ALL PASS**. Exact cached/full parity and
reset checks passed; cached median **24.4 ms** versus full **313.4 ms**, 10/10 recorded
wake clips at 0.4, zero false positives over 125 TV frames (48.41 seconds overall).
The earlier loaded 124.1-ms failure remains recorded above; neither run measures actual
recording-enabled acoustic/resource coexistence.
