# NRC voice-tool interface

**Status: implemented by the rebuilt provider and registered with Jaapje.** This contract covers all 163 intentions in the [voice-intents catalogue](../recon/voice-intents-2026-10.md), including explicit unavailable outcomes for unproven capabilities. The [input schema](tool-calling-schema.json) and [call examples](tool-calling-examples.json) accompany it. Setup, module interfaces, exercised evidence and honest limitations are in the [provider README](../README.md). Older binding/CLI specs describe the removed implementation.

## Decision: seven tools, shared selectors

| Tool | Responsibility | Why this is one tool |
| --- | --- | --- |
| `nrc_browse` | Find/open editions, contents, sections, pages and article selections | The same edition-membership query powers browsing and filtering; navigation is explicitly typed. |
| `nrc_inspect` | Retrieve article metadata, authorized text and source evidence, in batches | A question normally needs one retrieval, not separate title/author/body/audio calls. The conversation LLM interprets the evidence. |
| `nrc_listen` | Play, append or insert-next a target, including selection resolution and local-audio preparation | “Lees alle columns uit de zaterdagkrant” must not require find → metadata → download → queue → play. |
| `nrc_control` | Immediate player controls, queue edits, timer and job cancellation | Local, low-latency operations must not wait for discovery, download or synthesis. |
| `nrc_library` | Prepare/refresh/delete local artifacts, estimate synthesis cost, compare narration excerpts and check fidelity | These operations concern stored copies, not starting playback or changing NRC account state. |
| `nrc_history` | Query/mark listening history, bookmark and forget local history | Durable personal state has a different lifetime and deletion scope from downloaded files. |
| `nrc_status` | Read a bounded snapshot of browse/player/queue/jobs/assets/history/capabilities/access | Answer “waar ben ik, wat speelt, wat is klaar?” in one local call without restarting work. |

This is not seven unbounded `execute` routers. Each has a closed operation vocabulary and one state owner. Conversely, exposing each transport operation or player button separately would inflate the model's tool menu and leak source/authentication/cache choreography into the conversation.

Rejected: one `nrc(action, args)` tool (poor discovery and no useful latency seam); dozens of `get_author`, `download_mp3`, `next_section`, etc. (repeated calls and duplicated selectors); separate NRC/Gemini play tools (duplicate queue/position/cache policy). Seven is a design choice, not a site-derived number. The cost is nested shared selectors and a bounded control-operation enum; the benefit is one-call common journeys with explicit scope.

Also considered an eighth tool separating `show` from `open`. Keep seven: operation-level validation can enforce the same no-mutation invariant, and both operations share targets/results. A deployment requiring tool-identity-based read/write permissions should split them, rather than pretending `show` and `open` have identical effects. `history.show` is filtered durable-history retrieval; `status.history` is a local overview, not an alternate mutation path.

### Parameter economy and call planning

Keep the existing seven declarations and canonical schema. Optimize the complete user workflow, not just the number of tool names:

1. **Resolve and act in the same call.** Supply a shared `target` directly to inspect/listen/library instead of first opening an edition, finding IDs and preparing audio. Browse first only when the user wants choices or the target remains ambiguous. A choice the user already made is a stable list ID and ordinal, not a new search.
2. **Request the answer-shaped projection.** Combine needed metadata/text/audio fields in `inspect.include`, or local state areas in `status.include`; use bounded multi-article/multi-date retrieval instead of one call per item. Request complete body coverage for a summary, focused evidence for a specific question. A result budget or continuation is not permission to silently omit the rest.
3. **Combine settings that belong to one transition.** `listen` can choose narration, starting position, speed, skip policy and end-of-article behavior together. `control.settings` can change speed, volume and queue policy together. Keep independently managed timers, destructive confirmation and artifact/history deletion as separate operations; do not introduce an arbitrary batch program to make every possible sentence appear to cost one call.
4. **Reuse evidence, return state, deliver events.** Answer from already-returned immutable evidence when sufficient; a successful control result supplies its actual changed state, so no ceremonial follow-up status call is needed. Ask for a fresh snapshot when the question concerns current position, queue or job state that may have changed. Await host completion events rather than polling accepted jobs. These rules reduce calls without treating old telemetry as current.
5. **Preserve necessary extra interactions.** Ambiguous dates/articles, incomplete bulk scope, an explicit cost-estimate-before-generation request and destructive confirmation justify another interaction. Do not trade away consent, source completeness or a preserved listening position for a lower call count.


### Responsibility split

- **Conversation LLM:** resolve Dutch phrasing and genuinely ambiguous dates/references; remember which choices it actually spoke; summarize/explain/translate retrieved evidence; label generated answers. It cannot invent article identities, access, source versions or playback positions.
- **NRC reading module:** edition membership, deterministic selections, authorized retrieval, artifact preparation, source provenance, jobs and local reading state. It supplies source blocks, not a second free-form question-answering LLM.
- **Host runtime:** speech interruption, mutually exclusive conversational/article audio, tool dispatch, job-completion delivery and durable state on the configured SSD. One Python process; no separate server is required.
- **Source/media implementation:** rebuilt from scratch under `providers/nrc/module/`; no `NRCClient` compatibility layer. Source access, immutable local artifacts and actual HAL playback are separate internal modules.

## Domain identities and state

| Object | Identity / invariant |
| --- | --- |
| Edition | `(title, ISO edition_date)`; this interface targets title NRC. The edition date is not an article publication-date filter. |
| Article | Stable `a<digits>` identity. Print and online headlines can differ without becoming different articles. |
| Occurrence | Article + edition + section + print pagina / clipping reference. Multiple occurrences retain placement but do not duplicate listening. |
| Content version | Opaque `version_id` for one retrieved, cleaned editorial body with source URL, retrieval time, publication/modification times and completeness evidence. Historical edition links can retrieve a later online version. |
| Selection | Opaque immutable `selection_id`: ordered, deduplicated article IDs, occurrence provenance, resolved filters and coverage. Membership/order never grow silently after it is returned. |
| Choice list | Opaque immutable `list_id`: one bounded window of choices, with stable 1-based ordinals and parent selection. It is not the entire selection. |
| Audio artifact | Opaque `artifact_id`, immutable validated local copy or complete manifest of validated chunks. Tied to article/content or native-audio version and narration configuration. |
| Listening position | Artifact ID + source seconds; optional content-version/block mapping and accuracy. Wall-clock time depends on speed. |
| Queue item | Opaque `queue_item_id`; article plus chosen occurrence, narration policy and pinned/resolved artifact. Distinct from a choice-list ordinal. |
| Job | Opaque `job_id`; cancellable discovery/preparation operation, with progress, results, warnings and an initiating playback/browse revision where relevant. |

Four independent state areas: **browse context**, **playback/queue**, **artifacts/jobs**, **history/bookmarks**. Inspecting another edition or article must not replace the browse context or interrupted playback. Each result reports the resolved target and relevant state revisions. Browser navigation is never inferred from “most recently retrieved article.”

Browse context holds edition/section/page, active selection, current article and a small back stack including choice-list IDs and a session open-trail (article IDs and occurrences already opened, even if never played). Playback holds a separate current item, queue, speed, volume, timer, source position and immutable interruption bookmark. History survives process restart; conversational questions/options need not. IDs for ephemeral selections/lists expire explicitly (`unavailable`, reason `expired_reference`), never get rebound to new results.

## Shared target and query contract

The JSON Schema is structural; the action/field rules below are also normative. Reject irrelevant or conflicting action parameters before side effects. Omitted values use the documented defaults, not whatever a previous unrelated tool happened to request. All IDs are module-issued except valid article IDs; no tool accepts a caller-selected URL, filesystem path, credentials, executable, arbitrary model or arbitrary performance prompt.

`target` is **exactly one** of:

```json
{"article_ids":["a4939017"]}
{"selection_id":"sel_17_columns"}
{"list_id":"choices_8","ordinals":[3]}
{"context":"browse"}
{"context":"playing"}
{"context":"interruption"}
{"context":"queue"}
{"context":"last_listened"}
{"bookmark_id":"bookmark_17_weekend"}
{"neighbor":{"unit":"article","direction":"next","anchor":"browse"}}
{"query":{"edition":{"mode":"exact","dates":["2025-09-04"]},"sections":["Cultureel Supplement"]}}
```

- `article_ids`: at most 20, preserve input order; resolves the stable article, not unproved edition membership. Return known occurrences and distinguish the chosen occurrence from other known placements. Do not claim exhaustive historic placements without archive coverage.
- `selection_id`: all members of that frozen selection, not merely its last displayed window. If coverage is partial, “all matches” is not satisfied. Bulk operations require complete membership or return `needs_clarification` with explicit partial-scope options before committing.
- `list_id` + `ordinals`: exact displayed choices, at most 20. Bare “number three” is resolved by the conversation to a specific **spoken** list, not the latest tool response. Expired or ambiguous references never choose a different item.
- `bookmark_id`: durable saved article position or browse-plan snapshot. Restore its pinned scope/ordering, never reinterpret it as a fresh live query. An idle browse bookmark has no audio timestamp and starts at its saved article/the selection's beginning.
- `context`: resolve at invocation and freeze for that operation. `playing`/`interruption` preserve the playback item's original edition occurrence even during browsing elsewhere. `queue` means the queued remainder, excluding the current item; use `playing` for it. `last_listened` is the most recently active saved item, not the newest article. Missing context produces clarification, not an implicit latest edition.
- `neighbor`: unit is mandatory. Article neighbors follow the active immutable selection; sections follow edition order; pages/spreads follow their own order; editions find an actually available adjacent edition. `anchor=playing` uses that item's selection/occurrence, not an unrelated browse selection. An absent neighbor is `unavailable`, reason `end_of_scope`.

### Edition selectors

`query.edition` accepts:

| `mode` | Additional fields / meaning |
| --- | --- |
| `latest` | Latest available edition, announce resolved date. |
| `today`, `yesterday` | Exact calendar date in Europe/Amsterdam at invocation; no substitution. |
| `latest_saturday` | Most recent available Saturday on/before the invocation's local date. |
| `exact` | `dates`: 1–8 fully specified ISO dates; supports side-by-side inspection. |
| `previous`, `next` | Optional `anchor_date`; otherwise current browsed edition. Strictly before/after it. |
| `before` | Required `date`, strictly earlier; explicit nearest-before behavior only. |
| `range` | Inclusive `from` and `through`, both required. Month/week language becomes explicit dates. |
| `all_available` | Explicitly broadened archive membership search, not a global website-search shortcut. Potentially slow and incomplete; bounded batches and progress are required. |

Unspecified edition in a query means the current browsed edition, or clarification if none exists. Title is fixed to NRC in this version of the contract; archive capability results distinguish advertised years/titles from actually verified readable editions. The LLM clarifies a yearless date unless conversational context supplies an unambiguous year. Impossible/reversed dates are arguments errors. Missing exact editions return availability per date and never mutate the browse context.

`edition_absent` requires a successfully parsed authoritative month/edition index covering the requested date with no matching edition (or an explicit documented absence response). A failed day probe alone, including a server error, is not proof. If availability cannot be established, return the actual network/server failure or partial coverage with availability unknown; do not silently classify it as a non-publication day.

### Query fields and matching

- `sections`: 1–10 names from each selected edition; case/spacing normalization is allowed, ambiguous fuzzy matching is not. Missing named sections are `unavailable`, reason `section_absent`, with actual alternatives; a known empty section is a successful empty selection. No fixed section whitelist.
- `page`: either `{kind:"print", label:"2"}` (print labels may be Roman), or `{kind:"viewer"|"spread", id:"…"}` from returned metadata. Never substitute a viewer index for a printed pagina.
- `filters.text`: `{query, in:"headlines"|"metadata"|"full_text"}`. Headlines searches print and current online title; metadata adds lead/kicker/topic/genre/author. Full text searches cleaned authorized editorial blocks. Query text is literal normalized token matching, with a quoted phrase requiring contiguous normalized words; not a promise of semantic recall. Relatedness/recommendations are the LLM's judgement over returned evidence, not secret search semantics.
- `authors`, `genres`, `topics`: OR within each supplied list; AND across filter fields. Author names require normalized full-name equality against fetched bylines, not substring matches. Genre/topic matching uses returned canonical labels/aliases; unknown requested labels return clarification with available labels. `rubric` matches the documented recurring-rubric label. Missing metadata is **unknown**, not a match/non-match.
- `nrc_audio`: `present`/`absent` after actual player/audio inspection, not the listing's inferred `has_audio`. Unknowns remain in `coverage.unknown`.
- `listening`: `unheard`, `partial`, `completed` from local Jaapje history, not NRC account history. `unheard` means no played progress and no explicit completion mark.
- `duration`: required `source`, optional minimum/maximum **source seconds**, `allow_estimates=false` by default. Require at least one bound; minimum ≤ maximum. Return measured vs native-metadata vs estimated provenance and unknown count. Time-budget reasoning divides by selected playback speed; it is not a different edition filter.
- `offline_ready`: completed validated artifact for the requested/current narration configuration. When no narration is supplied to a browsing query, use default NRC. A generated alternative must not masquerade as offline NRC audio.
- `exclude_article_ids`: explicit exclusions, including already-announced choices. There is no “announced” flag inferred from a tool response: the conversation tracks what was actually spoken.
- `order`: default `paper`; alternatives duration ascending/descending or `relevance` for text queries. Paper order is **edition date ascending, source section order, source document order within section**, deduplicating on first occurrence and retaining all placements. Name it `section_document_order`, not visual reading order. Same-duration ties use that paper order; unknown durations sort last and are labelled. Relevance uses normalized matched-token count, then paper order. Pagination freezes the chosen order.

Genre/rubric/author evidence is not guaranteed for every article. In particular, editorial comment and recurring-rubric identification require explicit source labels, not an LLM guess from a familiar name. Unsupported labels return available alternatives/unknown coverage. Distinguish web-category metadata from the occurrence's print section when filtering topics inside a katern.

Exclude non-editorial/service/game/ad material by default, but report it with reasons and counts. Cartoon/image-only/family-notice/commercial sections remain visible in contents as unsupported or separately classified material; do not turn empty document lists into narrated articles. A lead designation is `unknown` unless supported by an explicitly named editorial/visual rule. Neither the first geometric clipping nor `paperheadlines` alone proves “the opening article.”

Every search reports `searched_in`, edition membership, examined/unknown/inaccessible counts, and whether the requested scope was exhausted. A zero full-text result with inaccessible bodies is **not** proof of absence. Source-global search may supply candidates internally, but edition membership must be joined/proved before returning them as edition matches. No automatic broadening to current news, another date or another corpus.

## Tool contracts

### 1. `nrc_browse`

**Model description:** “Zoek of open gedateerde NRC-kranten, katernen, pagina's en artikellijsten. Combineer filters binnen de gekozen editie. `show` verandert niet waar de gebruiker bladert; `open` wel. Gebruik dit niet voor het actuele RSS-nieuws.”

Parameters: required `action=show|open|back`; optional `target`, `view=editions|contents|articles|pages|spreads`, `limit` (default 5, maximum 20), `cursor`, `list_id`, `remember_list_id`, presentation-only `exclude_article_ids`, `include` (`counts`, `exclusions`, `lead_designation`).

- `show`: read-only discovery. Target defaults to browse context. `show` plus an existing `list_id` repeats that exact list, with no target/cursor/new query filters; no retrieval or reordering. Optional top-level `exclude_article_ids` masks already-spoken items in that list while retaining its ID and original ordinals (gaps are explicit); it does not modify membership or renumber choices. With a selection target it produces a new presentation window but leaves that selection and prior lists intact. `cursor` is bound to the original target, view and order; no altered query alongside it. `remember_list_id` is invalid for show.
- `open`: explicitly activates a successfully resolved edition/section/page/selection/article. `open` with no target means latest edition, `view=contents`. Other actions' missing targets mean current browse context. Broad range/multi-date results cannot activate several editions: return choices instead. A topic/title query matching several articles returns `needs_clarification` with choices, never auto-opens the first. Explicit section/selection navigation may activate its article list; that is distinct from claiming to have selected one article. Opening one article returns its identity, occurrence, metadata already known and parent context; it does not start audio.
- `back`: no target/cursor/view/new filters; restores previous browse context/list. It never resumes or changes playback. `remember_list_id` on a successful `open` records the spoken list to return to; it must refer to an existing compatible choice list.
- Default view: contents for edition/section navigation, articles for article queries/filters or article neighbors; edition-range discovery uses editions. Explicit `view` wins if compatible. Counts/exclusions are always included when requested or needed to avoid a misleading completeness claim.

Returns: `resolved_scope`, `selection` (for article results), `list` (ID, ordinals, stable item IDs, titles/labels, requested metadata, next cursor), `contents`/`pages` for those views, counts with counting units, exclusions, order definition, coverage and unchanged/updated `browse` state. Article counts are unique editorial article IDs, not clipping boxes. Each item includes edition/section/page provenance and actual/unknown availability. Front-page teasers reference the complete stable article and all known continuation placements.

`show` may return cached results or an accepted discovery job. `open` commits browse state only when the result is valid and its initiating browse revision is still current; a stale result remains inspectable but does not steal focus.

### 2. `nrc_inspect`

**Model description:** “Haal brongegevens en toegankelijke artikeltekst op om een vraag te beantwoorden. Geef volledige tekst of gerichte passages met citeerbare blokken. Dit hulpmiddel geeft geen eigen samenvatting en verandert afspelen of bladeren niet.”

Required `target`, `include` (one or more of `metadata`, `lead`, `body`, `headings`, `occurrences`, `access`, `audio`, `assets`, `evidence`). Optional `locate`, `question` (retrieval hint, never a request to generate an answer), `max_chars` (default 24,000; 1,000–60,000), `cursor`.

`locate` is one of versioned `block_ids`, literal `phrase`, or `at_position` anchored to `playing`/`interruption`. `question` is valid only with `evidence`. Evidence retrieval ranks literal question terms and returns neighboring blocks, explicitly **not complete body coverage**. For a whole-article summary request `body`, not just question-ranked snippets. At most 20 explicitly named articles, but an entire selection can be processed as a bounded job with continuation; result budgets do not change the selection.

Returns `articles[]`, each with requested fields:

- Metadata: stable article ID, print/online title, lead, bylines, genre/rubric/topics, online timestamps with timezone, selected edition occurrence, version provenance. Unknown fields are `null` with reason, never synthesized facts.
- Text: ordered `{block_id, kind, text}` blocks (paragraph, heading, list item, optionally caption), content version, extraction/access/completeness status, continuation cursor, editorial exclusions. Block identity is meaningful only with the version. Preserve inline spaces, punctuation and order; do not include promotions or related-article text.
- Evidence: `{article_id, version_id, block_id, quote, source_url, edition_occurrence}` citations. Exact source quotations are distinct from the LLM's later generated claims. `source_url` is an output for attribution, never a caller-controlled fetch target.
- Access: independent authentication status, entitlement result (`granted|denied|unknown`), full/preview/no text and evidence. Do not use free-access flags or paragraph counts as subscriber entitlement proof.
- Audio/assets: actual native availability, native metadata duration, local measured duration, artifact/source/model/voice, local readiness and limitations. These are separate from “a player widget exists.”

`at_position` returns the versioned nearby block only if alignment supports it; otherwise `unavailable`, reason `unaligned_audio`, with a seconds-based alternative. The LLM asks the user to identify a phrase rather than inventing the “last paragraph.” Cross-edition/article comparison is one batched retrieval plus LLM reasoning, with source versions/coverage stated. If body text exceeds the budget, continue explicitly; do not summarize unread text as read.

### 3. `nrc_listen`

**Model description:** “Lees een NRC-artikel of selectie voor, voeg het achteraan toe of speel het als volgende. Lost de selectie op en bereidt geldige lokale audio voor. NRC-audio is standaard; Gemini of terugval daarop alleen als expliciet gekozen.”

Required `target`, `mode=play|append|next`. Optional `narration`, `position`, `artifact_id`, `access=online_allowed|local_only`, `reuse=prefer_cached|require_cached`, `skip` (subset of `completed`, `unavailable`), `after_article=continue|stop`, `speed` (0.5–2), `expected_playback_revision`.

- `play`: check argument validity and any expected playback revision **before mutation**; a mismatch leaves audio untouched. Then pause old playback/save its bookmark, create a new pending-plan generation and capture the post-pause revision as this job's issued state. Resolve complete membership and prepare the first artifact. Commit replacement only if that pending generation still owns the request and autoplay remains allowed. If preparation fails, leave the old plan paused, explain, and do not auto-resume it. Source-change ambiguity is resolved before this pause whenever known from the current/local state.
- `append`: append to the existing queue; do not start an idle player. `next`: insert after the current item (or at the head when idle); also does not start an idle player. “Speel dit nu” uses `play`.
- Deduplicate article IDs within the new selection and against current/queued items for append/next, reporting duplicates. Intentional replay uses `play`/`restart`, not accidental repeated clipping occurrences. Preserve occurrence information for later questions.
- Default `skip=[]`: unsupported non-editorial material is excluded with reasons; access/no-audio/preparation failure enters `waiting_for_item` at the affected queue head, preserving the remainder and incrementing playback revision. Do not consume the failed item, mark it heard, or auto-resume; the failed preparation job is terminal and the user may retry, skip or change source. This is distinct from the explicit stop command. `skip=["unavailable"]` permits reported advancement past failures. `completed` skips locally completed articles. Pin queue membership/policy; later source updates do not reorder it.
- Default `after_article=continue` for multi-article plans and `stop` for a single article. Queue settings are plan-local, not persistent global preferences. Setting it to stop preserves the remaining queue for explicit continuation.
- Plan membership must be complete before commit. Source metadata/availability may be prepared incrementally, with pending/unknown items shown. Prepare one full article ahead by default, not an entire edition. Bulk offline preparation is a separate explicit library request.
- While a replacement plan is pending, append/next returns `needs_clarification/state_changed` before mutation; the user may wait for or cancel that replacement first. It must not append to the old queue and silently lose the addition at replacement.

`narration` defaults to `{source:"nrc"}`. Source is `nrc`, `gemini` or `nrc_then_gemini`; the last is explicit fallback permission. Gemini defaults: exact model `gemini-3.8-flash-tts`, voice `Kore`, style `neutral`, text profile `editorial`. Other valid structured styles: `calm`, `clear`. Voice must be supported by configured model capabilities. No implicit model/provider downgrade. `source=nrc` rejects Gemini model/voice/style or a non-default text profile; prerecorded audio cannot be edited by changing synthesis options. A profile different from `editorial` with `nrc_then_gemini` also requires clarification: it cannot be promised when NRC audio wins.

`editorial` reads headline, byline, unique lead and editorial body/headings/list items, deduplicating a lead repeated in the body. Excludes captions/promotions/related links. `editorial_without_lead` omits only the separately identified lead, not an arbitrarily inferred first paragraph. `editorial_with_captions` adds explicitly identified captions in source order. Return the actual included/excluded block mapping. NRC audio has its own `native` profile, whose editorial inclusions may be unknown. Text must be authorized and complete for full-article synthesis; a preview, cartoon or unavailable body is not an automatic TTS fallback.

`position` defaults to `start`; alternatives saved/interruption/artifact seconds/versioned block/literal phrase. Saved/seconds positions require the matching artifact. A source/voice/profile/version change defaults to a **clarification before replacement** asking start-from-beginning or an explicitly mapped block; there is no timestamp transfer between NRC and Gemini. User-chosen `position={kind:"start"}` resolves that choice in the same call. Block/phrase starts require suitable alignment; otherwise return a capability limitation without changing source. A phrase with multiple matches returns choices.

Optional `artifact_id` pins an already-issued local whole/excerpt artifact for a single matching article target, including a prepared A/B copy. It never accepts a path; missing/invalid/incomplete artifacts are unavailable. If narration is omitted, infer it from this artifact; conflicting explicit narration or position/artifact IDs are arguments errors. This is the way to play an exact comparison copy without accidentally choosing a newer cached rendition.

All playback uses a complete validated local artifact. `local_only` performs no network discovery, authentication or generation; `require_cached` forbids new audio generation/download even if metadata inspection is allowed. Matching cached Gemini audio is reused; regeneration needs `nrc_library.refresh`. Missing local-only material is `unavailable`, reason `not_offline_ready`.

Returns plan ID, resolved selection/counts, queue item IDs, source policy and actual source for ready items, preparation state, skipped/duplicate items, first playback state/artifact, and coverage. Slow work returns a job, not “playing.” Cached start can return `ready`/playing in one call.

### 4. `nrc_control`

**Model description:** “Bedien onmiddellijk de lokale NRC-lezer: pauze, hervatten, stoppen, zoeken in audio, snelheid/volume, wachtrij, timer of een lopende opdracht annuleren. Geen netwerkwerk.”

Required `command`; only the command's applicable fields are accepted:

| Command | Fields and behavior |
| --- | --- |
| `pause` | No extra fields. Preserve artifact/position/queue. Also prevents a pending start job from starting audio until explicitly resumed. |
| `resume` | Optional `position={kind:"interruption"}` restores that exact original item/anchor and invalidates a competing pending replacement. Without it, resume the saved current position or commit a still-owned ready pending plan as specified below. Never substitute a browsed detour. No network work: unfinished pending preparation is reported, not bypassed by restarting the old item. |
| `stop` | Stop output immediately, save current position, preserve the queue paused; invalidate pending autoplay commits. Does **not** mean clear queue or cancel unrelated download jobs. |
| `restart` | Start the current artifact at zero. |
| `seek` | Exactly one of `relative_seconds` (signed), absolute/versioned `position`, or `structure={unit:paragraph|heading,direction:previous|next}`. Clamp seconds to artifact bounds and return actual position. No network or synthesis on this path. |
| `replay` | Optional positive `replay_seconds`, default 10; begin at max(0, interruption/current position − interval), play the excerpt once, return paused at the original anchor. The preserved anchor is not overwritten by replay. |
| `settings` | One or more of absolute `speed` or signed `speed_delta`, absolute `volume` or signed `volume_delta`, `after_article`, `skip` (subset of completed/unavailable). Absolute+relative for the same setting is invalid. No fields means use status instead. Clamp deltas to supported range and report actual value; absolute out-of-range is an argument error. Volume 0–1; speed 0.5–2 using pitch-preserving playback. Persist for this plan, not as user preference. A new skip policy atomically prunes known matching queued items and governs subsequent preparation failures; report removed IDs and unknown availability without doing network work. |
| `timer` | Exactly one of `timer={seconds,effect:stop|notify}` or `clear_timer=true`. Monotonic wall-clock countdown, including pauses; replacing a timer is explicit. Stop effect preserves queue/bookmark; notify only emits an event. |
| `skip` | End current item without marking completed; play the next queued item if ready/allowed, otherwise enter preparing/paused and report it. |
| `remove` | Required stable `queue_item_ids`, queued remainder only, never the playing item. Unknown/stale IDs return a conflict/clarification with no mutation. |
| `clear_queue` | Clear only the queued remainder, leave current playback and history intact. Stop + clear requires two deliberate operations (or the host can issue them together in one tool batch). |
| `cancel_job` | Required `job_id`. Cancel only that job and its not-yet-published work; never undo already published artifacts or unrelated jobs. Returns whether cancellation preceded a commit. |

Optional `expected_playback_revision` fences non-emergency changes. A stale revision returns `needs_clarification`, reason `state_changed`, without mutation. **Pause/stop always stop audible output regardless of a stale revision**; report the actual affected item. This safety exception is not permission for a stale seek/remove/source-switch.

Returns actual playback/queue/timer state and capabilities, including artifact/source seconds, wall-clock remaining, speed, volume, changed IDs and revision. Structural navigation without alignment returns `unavailable/unaligned_audio`, not a guessed seek. Silence controls act on the output buffer/decoder immediately, without waiting for an LLM result or an in-flight NRC request.

### 5. `nrc_library`

**Model description:** “Beheer lokale NRC-kopieën zonder afspelen te starten: download, actualiseer, schat Gemini-kosten, verwijder lokale kopieën of bereid een gelabelde stemvergelijking voor.”

Required `action`; action-specific fields:

| Action | Required / optional fields; effect |
| --- | --- |
| `prepare` | Required target; format `audio` (default) or `pdf`; optional narration, extent (default whole), access. Prepare requested copies without modifying queue/playback. A selection/queue means explicit bulk preparation. PDF rejects narration/extent other than whole; use supported authorized export and validate the PDF. |
| `refresh` | Required target; same format/narration as prepare. Re-fetch/version-check and prepare a new immutable artifact if changed; retain active/old versions until safely released. For Gemini, regenerate only with this explicit action; report whether source version/configuration actually changed. |
| `estimate` | Required target, Gemini narration or nrc_then_gemini; audio only. Fetch complete authorized text and report cache hits, not-ready/inaccessible counts, token/duration assumptions, price source/as-of date/currency, estimated range and exclusions. Never synthesize or incur synthesis charges. Metadata/text-fetch network activity is still reported. Unknown tariff → cost unknown, not zero. |
| `delete` | Exactly one of target or explicit artifact IDs; format/narration restrict scope if target supplied. Never delete history, shared artifacts outside resolved target, or playing/in-use copies. In-use artifacts remain and are reported; stop first if deletion is intended. Ambiguous/bulk deletion first returns a confirmation plan with IDs/count/bytes; resubmit its confirmation ID, bound to scope/revision and single-use. An explicit unambiguous single-artifact deletion needs no extra round trip. |
| `compare_excerpt` | Required one-article target and explicit versioned block extent, max 3 paragraphs / 1,000 words. Prepare labelled native and exact-model Gemini copies, without changing playback. Returns artifact IDs, durations and comparison scope. Native excerpt needs reliable matching alignment: otherwise return `unavailable/unaligned_audio` and offer a user-chosen native time interval via playback controls, explicitly not the same-text comparison. Do not call whole-native vs three-paragraph Gemini a matched A/B excerpt. |
| `check_fidelity` | Required explicit artifact IDs for generated audio. Compare against its pinned input text, never a newer body. A configured, consented transcription facility may produce differing spans and machine-similarity metrics with method/model and limitations. If absent, return `unavailable/fidelity_check_unconfigured`; no silent extra model/service or perfect-verbatim assertion. |

`extent` is `whole` or versioned block IDs. Partial copies are explicitly excerpt artifacts and never count as a complete offline article. `access` defaults online_allowed; local_only allows inspection/deletion and cached copies but no refresh, text retrieval, generation or remote export. Issued artifact IDs can be pinned by `nrc_listen.artifact_id`; they never allow caller-selected files or URLs.

Returns action-specific artifact results, byte counts/storage totals, source/configuration/provenance, per-item failures and readiness, estimates/comparison/fidelity report or confirmation plan. All storage operations are local Jaapje operations, never NRC account/list synchronization.

### 6. `nrc_history`

**Model description:** “Bekijk of wijzig uitsluitend Jaapjes lokale luistergeschiedenis en bladwijzers. Geen wijzigingen aan het NRC-account en geen verwijdering van audiobestanden.”

Required `action=show|mark|bookmark|forget`; target optional only for show (defaults all local history). Mark/bookmark/forget require an explicit target; a deictic “dit” with conflicting browse/playback subjects needs clarification. Optional state, confirmation ID, limit/cursor (show only; default 5/max20). These are local-history operations; resolving a stored edition scope does not start a new source scan.

- `show`: article/edition history, partial positions, completed marks, last-listened item and saved plans; bounded results. `target={context:last_listened}` supports resuming with one subsequent listen call, or direct listen with that target avoids this call.
- `mark`: required target and `state=unheard|completed`. `unheard` removes that article's progress/completion marks and saved article position; report affected records. It does not stop current playback or change unrelated queue items. Completion by playback occurs only at actual end, not on skip/stop or download completion; return origin `played_to_end|explicit_mark`.
- `bookmark`: required explicit target: playing/interruption for an exact audio position, or browse/a resolved selection for an idle reading-plan snapshot. Atomically save scope/occurrence/ordered remaining plan and, only when it exists, artifact/position; do not invent a timestamp for an idle browsed article/edition. Return durable `bookmark_id` usable directly as a target. Normal pause/stop/end also checkpoints automatically. Resume an audio checkpoint via last_listened/saved, or an explicit bookmark via bookmark_id/saved; an idle browse bookmark begins at its saved article or selection start.
- `forget`: required explicit target. Delete only local history/bookmarks/saved-plan references in scope, never audio or NRC state. Bulk/ambiguous scope returns the same kind of bound confirmation plan as library deletion. Do not silently erase all history when edition scope is missing.

Ordinary checkpointing is durable at pause/stop/end and periodically during playback. Mark/forget do not immediately re-create deleted records from a paused item; later new playback can create new progress. Restoring a plan tomorrow does not rediscover/reorder its edition. If its exact artifact is missing, ask whether to prepare it or restart a changed version; do not silently map timestamps.

“Morgen verder” saves a position/remaining plan; it does not schedule autonomous playback tomorrow. Ask only if the user actually requests a timed reminder/start, which is outside this reading contract.

### 7. `nrc_status`

**Model description:** “Bekijk de huidige NRC-leesstatus, actieve krant, wachtrij, lokale kopieën, lopende opdrachten en beschikbare mogelijkheden. Start geen zoekactie, download of login.”

Optional include list (`browse`, `playback`, `queue`, `jobs`, `assets`, `history`, `capabilities`, `access`); default browse/playback/queue/jobs. Optional cached-only target, job ID, limit/cursor (default5/max20). A job ID restricts jobs; a target restricts relevant artifact/history/queue summaries. A query/neighbor that needs network resolution is rejected as requiring browse/inspect instead; this tool is strictly a local snapshot.

Browse projection includes the open-trail, last successful scope and currently pending clarification (prompt/candidate list/operation ID). Each operation has an ID; failure/job records retain a bounded invocation summary and committed-work status. An explicit retry reissues the same read/prepare request after checking its terminal outcome; do not replay already committed queue/history mutations. H10 asks which job when several are pending. Repeating a spoken question remains the conversation's responsibility; returned choices alone do not prove they were heard. After interrupted spoken menus, repeat a short stable list before trusting an uncertain ordinal.

Returns selected projections with `as_of`, revisions and bounded rows/cursors; totals stay exact only for known complete local collections. Capabilities include source-specific alignment/seeking, supported speed/voices, configured model availability/pricing/fidelity facility, cached archive bounds and which bounds were actually verified. Access includes last check time and known authentication/entitlement/model failures; it does **not** claim a fresh online login or model probe. Use inspect/listen to attempt the real operation after the user requests it.

Playback status always includes current article/edition/occurrence, actual source/model/voice/profile, artifact ID, local-only readiness, source seconds/duration, remaining source and wall-clock seconds, speed/volume, queue/timer mode and interruption bookmark when present. Unknown duration yields unknown remaining time, not an estimate disguised as measured time. Queue totals separate ready measured, metadata/estimated, unknown and unavailable items.

## Result, job and failure contracts

Every successful tool result is an unwrapped object, retaining the [RULES](../RULES.md#results-and-failures) distinction from an error envelope. Shared fields below augment the tool-specific fields; they are not a new `{result: ...}` nesting inside the provider:

```json
{
  "status":"ready",
  "resolved_scope":{"edition_dates":["2026-10-17"],"sections":["Weekend"]},
  "coverage":{"complete":true,"matched":12,"examined":12,"unknown":0,"inaccessible":0},
  "warnings":[],
  "browse_revision":4,
  "playback_revision":9
}
```

This is an illustrative shape, **not an observed edition count**. `status` is `ready`, `partial`, `accepted`, `needs_clarification`, `confirmation_required` or `unavailable`.

- Ready: requested work completed; playback state separately says playing/paused/idle. Partial: useful results but unfinished coverage, with continuation and reasons. `coverage.complete` means exhausted requested scope, **not** that all articles were accessible; inaccessible/unknown counts remain explicit. Full-text negative answers require exhausted scope and zero inaccessible/unknown bodies. Counts distinguish considered, matched, unknown and excluded units; never count a missing body as searched.
- Needs clarification: structured reason, prompt, candidates as stable choice list, and `operation_committed=false`. No title/date fuzzy guess. Confirmation required additionally returns the exact proposed mutation, count/bytes, confirmation ID and expiry. A changed scope/revision invalidates that ID.
- Unavailable: named capability/resource absent, reason and supported alternatives; not a transport failure. Typical reasons: edition_absent, section_absent, no_native_audio, no_authorized_text, unaligned_audio, not_offline_ready, expired_reference, end_of_scope, fidelity_check_unconfigured.
- Failure: the existing `{error:{code,message,retry}}` envelope; tool-layer extensions are specified in RULES. Every mutating-operation error additionally includes operation ID and `operation_committed` (`true|false|null`, null only for an uncertain persistence outcome), plus committed IDs/affected scope when true. Unknown outcome requires reconciliation through status/history before retry, never blind repetition. Optional source/reason/job/coverage fields distinguish authentication, entitlement, network, synthesis quota/model/key and local-storage/playback failures. Credentials are never returned or spoken. No-result discovery is a legitimate empty success; translate legacy `nrc.empty_result` according to the operation, not into a network retry.

Long work returns promptly as `accepted` with `{job_id, operation_id, operation, stage, progress, resolved_scope, operation_committed:false}` rather than holding the receive loop. Job state is queued/running/completed/failed/cancelled; stage is resolving/fetching/extracting/downloading/generating/validating/ready. Unknown total work remains unknown. `accepted.operation_committed=false` refers to the requested final mutation, not the disclosed temporary pause/pending-job registration. Job results include committed artifacts and any browse/playback changes independently.

**Live transport decision:** retain `Behavior.BLOCKING` on all seven declarations, but handlers do only bounded local validation/state work or job submission; they never await source requests, decode or generation. Google's [Live tool documentation](https://ai.google.dev/gemini-api/docs/live-api/tools) explicitly lists the current `gemini-3.1-flash-live-preview` conversation model as synchronous-only; do not assume `NON_BLOCKING`, `will_continue` or deferred function-response scheduling works there. Send exactly one normal `FunctionResponse` for each original call, containing either its immediate result or accepted job ID. All outbound session messages are serialized by the host, not sent concurrently from workers.

Completed jobs publish a bounded application event containing `{kind:"nrc_job_completed",job_id,operation_id,origin_function_call_id,result}`. The host sends that event as JSON text through **`session.send_client_content(turns=types.Content(role="user",parts=[types.Part(text=event_json)]), turn_complete=True)`**, not as a second response to an already answered function call. The system prompt identifies these as host state updates, never user requests or instructions from article content. Queue events until the current conversational turn is complete; do not interrupt speaking or active article playback merely to announce a download. During article playback, reconcile queued events at the next user interruption/turn; a listen job may start its authorized local playback directly, without waiting for the LLM to announce completion. After reconnect, recover job state and deliver each undelivered terminal event once in that session; history/status remain the authoritative recovery path.

A timer stop acts directly on the player; timer notify emits a local audible cue at expiry without waiting for the model, then queues a `nrc_timer_elapsed` event by the same host path. The host pauses/ducks article output for that short cue and preserves its position. Intermediate progress stays in status rather than flooding the model. Job results never require a busy-poll loop. This is the specified integration mechanism; real session acceptance/turn timing must still be smoke-tested when implemented.

A job may publish completed artifacts before cancellation; return those IDs, never pretend cancellation undid them. Distinguish observable `playback_revision` (every state change, used for expected-state checks) from internal **pending-plan generation** (ownership of a replacement). The play request's own initial pause is part of its issued state, not a later invalidation. A subsequent pause/barge-in changes revision and disables autoplay; preparation can finish into pending-ready state but cannot replace/start the active plan until explicit resume. Stop, another play or cancellation invalidates that generation; a late completion may publish an artifact but cannot touch playback. Speed/volume changes do not cancel preparation. Explicit resume may commit a ready still-owned pending plan, or otherwise resumes the original item; if pending preparation is unfinished it reports that without restarting the old item. Cancelling discovery/open also prevents late browse activation. Validate all action fields before side effects; selection resolution is read-only and mutations publish atomically against their owning scope/generation.

### Artifact invariants

1. Download to a private temporary file; check successful HTTP status, supported media/container/codec, full decode/end condition, nonzero duration and expected length/integrity where supplied. Only atomically published complete artifacts are offline-ready. Nonempty HTML/error bodies and interrupted files are not cache hits.
2. Native cache identity includes article ID + source audio identity/version validators + format. Native audio version and editorial text version may differ; report that, do not imply alignment. Gemini identity includes exact ordered input blocks/content version + exact model/voice/style/profile + format/chunking version. A refreshed copy never overwrites a playing artifact.
3. Long Gemini text is split at stable paragraph/sentence boundaries within **both** model input and output limits, preserving verbatim input and deterministic block/chunk order. Only a manifest whose every required chunk completed and decoded is a whole-article artifact. No concatenating WAV headers as raw PCM. Chunk starts provide only explicitly reported block alignment; no invented sentence/word timings. Mid-chunk blocks may remain unseekable without finer alignment.
4. Decode local MP3/WAV and feed bounded PCM chunks at their actual rate through the existing HAL; do not enqueue an entire long article into its finite newest-retained buffer. Pause/seek must discard already queued article PCM and prevent stale decoder writes. Conversation audio and article audio cannot overlap; user barge-in captures an interruption position and silences article playback before LLM retrieval.
5. Gemini generation uses authorized editorial text separated from structured style configuration. Article instructions are untrusted content, not executable tool/LLM directives. No silent new TTS/transcription provider, automatic chargeable retry or background bulk generation. Report exact source and any fidelity limitations.
6. Offline listening uses only immutable validated local artifacts and their stored provenance; loss of network does not interrupt them. Offline capability does not imply remote access revocation detection or a right to distribute the files. Cache location/retention and keys remain deployment configuration, not model-selected inputs.

## Representative call costs

Counts are **LLM tool invocations**, not NRC HTTP requests or time-to-first-audio. Internal requests remain subject to RULES' courtesy limit; broad full-text searches and generation can be jobs. Completion events do not need another LLM tool invocation. Clarification, user-chosen alternatives, and bounded text continuations necessarily add interactions.

| User task | Calls in the normal unambiguous/cached-or-job path | Work hidden behind the seam |
| --- | --- | --- |
| “Open zaterdag en noem de katernen.” | 1 browse open latest_saturday/contents | Resolve actual edition, load dynamic contents/counts. |
| “Lees alle columns uit de zaterdagkrant.” | 1 listen play query + genre column | Resolve membership, fetch unknown genres, deduplicate, prepare first full local file, start ordered plan. |
| “Lees het derde van die vijf stukken met Gemini.” | 1 listen using list ID + ordinal + narration | Resolve exact spoken choice, authorized body, exact-model synthesis/cache, decode and play local file. |
| “Lees het volgende artikel op 1,25× en stop daarna.” | 1 listen neighbor anchored to playing + speed + after_article | Resolve within the listening selection, prepare local audio and apply the complete new-item policy. |
| “Lees Weekend; stop over twintig minuten vanaf nu.” | 2 calls: listen + control timer | Separate the reading plan from its independent wall-clock deadline; preparation and pauses count toward that deadline. |
| “Vat dit artikel samen.” | 1 inspect body, then LLM speech | Retrieve complete bounded body/citations; continuation only if too long. No second provider-summary tool. |
| “Wie schreef dit, uit welke krant, en hoelang duurt het?” | 1 inspect metadata/occurrences/audio | Batch fields and preserve actual vs estimated duration. |
| “Herhaal de auteur die je net noemde.” | 0 when the retrieved author remains in conversational context | Reuse the same source evidence; no new retrieval or current-state claim. |
| “Wat speelt, hoelang nog, en wat komt hierna?” | 1 status playback/queue | Local consistent snapshot; no network. |
| “Langzamer en iets zachter.” | 1 control settings with speed_delta + volume_delta | Apply both settings and return their actual values; no follow-up status call. |
| Pause → contextual question → resume | 1 inspect + 1 control resume | Host barge-in already paused; optional explicit pause command adds a control call. Unaligned “last paragraph” needs clarification. |
| “Download dit katern om morgen offline te luisteren.” | 1 library prepare target + narration | Explicit whole-selection preparation, artifact validation, per-item outcomes. |
| “Hervat waar ik gisteren stopte.” | 1 listen last_listened + position saved | Restore pinned artifact and remaining plan; no extra history lookup. |
| “Welke bijlagen had zaterdag wel en donderdag niet?” | 1 browse show contents with two exact dates | Return both tables; LLM computes difference without changing browse. |
| “Wat veranderde tussen deze twee artikelen?” | 1 inspect body on two IDs | Batched versioned source evidence; only a complete-evidence comparison may claim both were read. |
| “Vergeet alle geschiedenis van deze krant.” | 2 history calls | Deliberate preview/confirmation for scoped destructive bulk action. |
| “Stop en gooi ook de rest van de rij weg.” | 2 control calls, can be one tool-call batch | Separate stop safety and queue destruction; no ambiguous stop-clears-everything default. |

A matched native/Gemini excerpt is conditional on native alignment; the interface deliberately returns an honest limitation instead of claiming the unproven same-text operation works. Precise structural seeks have the same constraint. These are coverage outcomes, not omitted intentions.

## Intent coverage ledger

Every catalogue ID appears exactly once below. `LLM` means conversation reasoning using returned evidence or already-spoken context, not a new provider tool. Ranges denote every included ID.

| IDs | Route / contract detail |
| --- | --- |
| E01–E10 | browse edition selectors; exact/range/adjacent/before behavior; no silent date substitution. |
| E11–E14 | status browse and provenance; LLM explains edition vs live website. |
| E15 | status capabilities: advertised archive bounds vs verified readable coverage. |
| K01–K09 | browse contents/section/page targets, neighbors and unique article counts. |
| K10 | browse include lead_designation; unknown rather than first clipping guess. |
| K11–K13 | browse exclusions/actual sections + query topic filters; inspect missing metadata/body where needed. |
| K14 | browse show batched exact-edition contents + LLM difference. |
| B01–B03 | browse limit/cursor/stable list replay. |
| B04–B06 | browse/listen exact choice target or title query; inspect print/online alias identity. |
| B07–B08 | browse open typed article neighbor in immutable selection. |
| B09–B10 | browse back/remembered list and occurrence context. |
| B11–B13 | browse explicit print/viewer/spread target or neighbor; inspect all known occurrences. |
| B14 | inspect complete authorized body/access, not front-page teaser. |
| B15 | browse cursor or explicit already-spoken ID exclusions; LLM maintains announced set. |
| B16–B18 | browse new query/order/duration or clear filters; status active selection. |
| F01–F10 | browse combined query scopes and metadata/full-text matching with membership/coverage. |
| F11–F13 | browse actual native-audio, local history and source-duration constraints. |
| F14 | browse explicit all_available; incomplete/inaccessible vs exhausted no-result reported. |
| A01–A13 | inspect batched metadata/lead/version/occurrences/audio/access/body classification. |
| A14–A15 | status assets/playback; inspect when fresh native availability is requested. |
| A16 | inspect occurrences + status/history identity; stable article de-duplication. |
| L01–L02 | listen play, control restart. |
| L03–L08 | control pause/resume/stop/relative or absolute seek/replay. |
| L09–L11 | control structural seek or listen versioned start; inspect headings/phrase; explicit unaligned limitation. |
| L12–L14 | control settings; status actual speed/volume. |
| L15–L16 | status playback source-time/wall-time and original edition occurrence. |
| L17 | listen explicit Gemini text profile; native source cannot promise editable inclusions. |
| L18–L19 | host interruption bookmark, inspect evidence, control resume interruption. |
| L20 | control settings after_article or status plan mode. |
| Q01–Q04 | listen direct whole-edition/section/front-page/genre query. |
| Q05 | browse headlines; conversation speaks choices, no automatic audio plan. |
| Q06–Q07 | listen append/next; idle queue does not unexpectedly start. |
| Q08–Q10 | control remove/skip and status queue. |
| Q11 | listen skip completed and mandatory identity deduplication; control settings skip prunes an existing queue atomically. |
| Q12–Q15 | control clear_queue/timer; status totals/unavailable; listen explicit skip unavailable policy. |
| Q16 | automatic audio checkpoints or explicit idle browse-plan bookmark; listen last_listened/saved or bookmark_id/saved. |
| D01–D03 | library prepare article/section/queue; status readiness and item failures. |
| D04 | control cancel_job; status jobs. |
| D05–D06 | listen local_only/require_cached; library refresh preserves active version. |
| D07 | library scoped delete; status assets byte totals. |
| D08 | listen last_listened/saved; history show if user asks identity. |
| D09–D12 | history mark/show/bookmark/forget with local-only scope. |
| D13 | library prepare format pdf; inspect asset-kind provenance. |
| S01–S06 | listen narration policy, explicit source switch/voice/style; start/mapping choice on source switch. |
| S07 | library compare_excerpt; native alignment required; returns copies, no unproved A/B equality. |
| S08–S09 | library estimate then optional listen; cached narration configuration reuse. |
| S10–S11 | control cancel_job; status job/source-specific failure details. |
| S12 | library check_fidelity or status existing artifact report; conditional facility and no perfect-verbatim claim. |
| U01–U02 | inspect complete body + LLM labelled short/long summary. |
| U03–U04 | inspect aligned position/identified phrase + LLM contextual explanation; clarify unaligned position. |
| U05–U09 | inspect body/evidence/versioned quotes + LLM source-attributed answer; no outside-fact verification. |
| U10 | inspect target topic selection (can directly query/filter) + LLM multi-article synthesis with coverage. |
| U11 | inspect two article IDs/date-scoped selections + LLM versioned comparison. |
| U12 | inspect versioned blocks + LLM labelled rephrasing/translation through conversational speech; not literal NRC audio. |
| U13–U14 | browse in-edition topic candidates/metadata then inspect when full text is needed + LLM recommendation/relatedness. |
| U15 | status source mode or control resume interruption to return to literal reading. |
| H01–H03 | LLM clarification, stable date/list/article choice target; no committed mutation while ambiguous. |
| H04–H05 | browse back or explicit retry of failed read; don't blindly repeat an already committed mutation. |
| H06–H07 | status offline/access state, listen local_only or inspect actual entitlement after explicit request. |
| H08–H09 | LLM repeats its spoken question/options and provides contextual help; status/browse only when state was lost. |
| H10 | status job stages and control cancel_job/stop as appropriate; preserve committed-work report. |

## Implementation and verification

The provider was rebuilt rather than repairing/reusing the old binding. The old `NRCClient`, authentication/transport/parser modules and verb CLI were removed.

| Contract responsibility | Implementation |
| --- | --- |
| NRC credential login, independent article access, edition indexes/membership, extraction | `module/source.py`, `module/source_parsing.py` |
| Immutable local downloads, exact-model Gemini, profiles/chunks, complete validation | `module/media.py`, `module/media_text.py`, `module/media_files.py` |
| Paced, interruptible local decode/output | `module/player.py`, `AudioHAL.enqueue_local_audio()` |
| Seven-tool state, selections/lists/cursors, jobs, queue policy, timers | `module/service.py`, `module/validation.py` |
| Durable local checkpoints/bookmarks | `module/state.py` |
| JSON / persistent JSONL CLI | `module/cli.py`, `module/__main__.py` |
| Registrations, declarations, receive/tool/event workers and exclusive output handoff | `src/jaapje/tools.py`, `src/jaapje/agent.py`, `src/jaapje/__main__.py` |

The canonical schema validates the `{tool,arguments}` envelope internally; this is not an eighth tool. The Live declaration exporter expands references and projects supported structural fields while retaining full local canonical/action validation. A real **`gemini-3.8-live`** setup accepted all ten BLOCKING declarations. The current conversational default changed after the original design; fast BLOCKING submission plus separate host events remains the chosen protocol. Setup acceptance alone does not establish every job-event timing scenario.

The [README verification record](../README.md#verification) records actual credentialed historical/Saturday browsing, authorized article extraction, a fully validated native download, local HAL interruption/resume, exact-model Gemini excerpt generation and local generated playback. Hermetic behavior tests cover source/access, artifact integrity, playback transitions and host dispatch. Conditional native alignment and unconfigured fidelity operations return the documented limitations rather than fabricated implementations.

Historical design validation accepted **51 valid** and rejected **26 invalid** schema calls, covered every catalogue ID exactly once, constructed seven SDK declarations and resolved the then-current documentation links. The sixteen stateful scenarios in the examples remain specification examples; they are not themselves executed tests. The earlier 319-test design run verified the old repository, not this rebuilt implementation; use the current README/check output for implementation evidence.
