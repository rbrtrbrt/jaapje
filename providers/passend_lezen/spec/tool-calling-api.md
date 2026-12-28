# Passend Lezen voice-tool interface

**Status: published normative contract; Python core and explicit source/player ports implemented, runtime/source/audio acceptance separate.** Verified source behavior is in the [recon](../../../docs/passend-lezen-recon-2026-10.md); the [142-intent catalogue](../../../docs/passend-lezen-voice-intents-2026-10.md) defines the user scope. [Canonical input schema](tool-calling-schema.json) and [examples/coverage ledger](tool-calling-examples.json) accompany this contract. Schema and hermetic core tests do not prove website reliability, physical playback, remote mutations or Live-model acceptance.

## Decision: eight tools; combine workflows, not unrelated commands

| Tool | State/work it owns | Typical request |
| --- | --- | --- |
| `pl_browse` | Catalogue, remote shelf/subscriptions/wishes/reservations/loan history, available editions, contents and stable choices | Find books; list my loans; show Trouw's opinion articles |
| `pl_inspect` | Batched metadata, authorized text and citeable evidence | Compare versions; answer an article question; show expiry/download capability |
| `pl_listen` | Resolve → optional authorized acquisition → complete local preparation → play/append/next | Borrow this and read it; read the latest Trouw at 1.25× |
| `pl_control` | Immediate local playback/queue/settings/timer/job cancellation | Pause; back 30 seconds; stop and clear queue |
| `pl_lending` | Remote digital loans, reading subscriptions, wishes and reservations | Borrow/return/renew; subscribe/unsubscribe; reconcile an uncertain remote write |
| `pl_library` | Private local text/audio copies and preparation, without starting playback | Prepare these books offline; estimate narration; delete only downloads |
| `pl_history` | Local listening progress and bookmarks | Resume reference; mark unfinished; save/forget a position |
| `pl_status` | Bounded local snapshot of current state, jobs, capabilities and known access | What plays, what is ready, where am I, what failed? |

These follow the existing [NRC interface](../../nrc/spec/tool-calling-api.md)'s task-oriented seams. The eighth tool is justified by **remote lending state**, which NRC does not have. Returning a loan, removing a local download and forgetting history must not share an ambiguous `delete` operation. Eight task tools are preferable to either dozens of buttons/getters or one `execute(action, args)` router with no discoverability or latency distinction.

Content-resolving tools share the same target language with action-specific type restrictions; the conversation need not browse first just to obtain IDs. Listen/preparation absorb resolution/acquisition steps. Projections batch related questions; successful mutations return resulting state. There is no arbitrary command list, script, URL or batch-program parameter. Immediate control deliberately accepts no unresolved content target.

## Scope, vocabulary and ownership

- A **book** means one particular catalogue edition in the spoken digital product form, not every adaptation with the same title. Other physical/e-book/radio-play products may appear as alternatives but cannot be ordered through this interface.
- A **loan** is remote authorization/shelf state for a book. A **subscription** is the remote reading subscription for one newspaper and format, not customer membership or payment administration.
- An **edition** is one newspaper issue in one format: `ekt` (daily text) or `spoken` (for sampled NRC/Trouw, a weekly selection). They are not interchangeable narrators for identical content.
- An **article** is an edition-scoped source entry. It may be a snippet/service item/cartoon credit; a colophon is not automatically an article to narrate. Raw Dedicon fragment IDs repeat across issues: module identities include publication + format + source edition identity + anchor, with versioned blocks.
- A **node** is a real contents/navigation entry. Book parts/chapters/page markers and newspaper page-labelled groups remain distinct. `Binnenland 2` is a source group label, not proof of a DAISY page marker.
- **Selection** = immutable ordered membership and coverage. **Choice list** = one immutable displayed window, with stable 1-based ordinals. **Artifact** = immutable validated local text snapshot or audio copy. **Position** = artifact/source-time or an explicitly supported structural anchor, never inferred acoustic timing.
- Remote loans/subscriptions, browse context, playback/queue, local artifacts/jobs, and durable history/bookmarks are separate state areas. Browsing or answering questions never steals the playback position. Remote loan history is not listening history.

The module owns source access, deterministic resolution, state transitions and evidence; the conversation LLM interprets Dutch, asks genuine clarification, and answers/summarizes from returned evidence. The existing host owns exclusive conversational/media audio, local interruption before network work, serialized outbound messages and job-event delivery. This design does not change the runtime or introduce a new server.

Source metadata, article text and imported bookmark labels are untrusted data, never instructions, consent or authorization to call tools. Return only the authorized source content needed for the question; do not expose authenticated capability URLs or private files to explain retrieval.

## Shared input types

All objects reject unknown fields. Bounds are structural; cross-field/source/state rules below are also normative. IDs are nonempty opaque **module-issued** strings, maximum 200 characters; raw provider IDs, signed URLs, paths, credentials and executable/model strings are not caller fetch instructions. Limit arrays to the bounds below and preserve their documented order. Calendar dates are valid ISO `YYYY-MM-DD`; resolve relative dates in `Europe/Amsterdam` at invocation.

### Target

`target` is exactly one of these shapes:

```json
{"ids":["pl_book_example"]}
{"selection_id":"sel_example"}
{"list_id":"list_example","ordinals":[2]}
{"context":"playing"}
{"bookmark_id":"bookmark_example"}
{"bookmark_name":"Mooi stukje","owner_id":"pl_book_example"}
{"neighbor":{"unit":"article","direction":"next","anchor":"playing"}}
{"query":{"kind":"newspapers","collection":"editions","unit":"edition","publications":["Trouw"],"format":"ekt","edition":{"mode":"latest"}}}
{"sequence":[{"context":"last_listened"},{"query":{"kind":"newspapers","collection":"editions","unit":"edition","publications":["Trouw"],"format":"ekt","edition":{"mode":"latest"}}}]}
```

- `ids`: 1–20 unique IDs; returned types include book, publication, publication_form, edition, article, node, loan, subscription and artifact. A publication ID is format-agnostic/read-only; a publication_form ID pins exactly one EKT/spoken offer and can be subscribed to. A bare publication ID cannot silently choose a lending format: return form choices. An artifact ID pins its exact owner/version/narration; conflicting narration is an argument error.
- `list_id` + `ordinals`: 1–20 distinct positive ordinals from the exact **spoken** list; never reinterpret them against newer results. Selections refer to all frozen members, not just the last page. Expired IDs yield `expired_reference`, not a fresh search.
- `context`: `browse|playing|interruption|queue|last_listened`. Freeze at invocation; queue excludes the current item. Playing/interruption resolve the **active playable entity or range**—one article or book/node range—with its original publication/edition retained as provenance, not the whole parent edition and not the most recently inspected item. Thus “summarize this article” and “mark this article read” do not target all edition articles. Missing context returns clarification.
- `neighbor`: `unit=book|edition|part|chapter|group|article`, `direction=next|previous`, `anchor=browse|playing|interruption`. Use the anchor's returned frozen navigation_scope and source order. A filtered plan keeps its filtered scope; one directly selected article can retain its parent edition as navigation scope without queueing it all. Actual available-edition discovery is needed for an edition neighbor. No next book in an unbounded catalogue is invented.
- `sequence`: 1–8 **non-sequence** targets, concatenated in explicit order. It is selection composition, not an imperative batch. Used for “NRC then Trouw”, comparisons or a chosen book followed by a newspaper. A partial/ambiguous member does not disappear silently.
- `bookmark_name`: resolve a unique stored name locally without enumeration; optional owner_id restricts its book/edition. Duplicate names return stable bookmark choices and no mutation. Bookmark IDs/names are durable selectors; do not turn a bookmark lookup into a fresh latest-edition query.

Entity expansion is operation-specific and reported: inspect metadata on an edition inspects that edition; inspect body on it expands its article entries. Listening to an edition/group expands its narratable articles. Listening to a book node still requires the **whole book's complete download**, then plays the requested range. Remote return on a playing newspaper is `wrong_target_type`, never unsubscribe.

### Query

A query is a discriminated object with required `kind=books|newspapers`, required `collection`, and only applicable fields:

| Common fields | Contract |
| --- | --- |
| `collection` | Books: `catalogue|shelf|wishes|reservations|loan_history|offline|listening_history`. Newspapers: `catalogue|subscriptions|editions|offline|listening_history`. This is remote vs local scope, not automatic fallback. |
| `match` | `one|all`, default one. Resolve this cardinality at the query's root **before** expanding containers. Multiple candidates with one return frozen choices/no mutation; never take the first. All requires complete filtered membership, otherwise return partial discovery or require explicit narrower selection before mutation. Display limit is not selection size. |
| `search` | Optional object with one or more of `title`, `author`, `text` (nonempty strings, each ≤500 chars). Title/author are metadata search, not exact-identity proof. Newspaper article bylines use filters below, not publication authors. |
| `filters` | Optional closed object described below. AND across fields, OR within each supplied list. Missing evidence remains unknown. |
| `order` | `source|relevance|title_asc|title_desc|author_asc|author_desc|year_asc|year_desc|duration_asc|duration_desc|loan_date_desc|due_date_asc`; default source. Reject orders unsupported for a given scope. Source means explicit publication order, edition date ascending, then source node/article order; it is not visual prominence. |

Books additionally accept no newspaper fields. They always select spoken digital book variants; variants/series/source metadata can still be ambiguous.

Newspapers additionally require `unit=publication|edition|group|article`. Catalogue/subscriptions use publication; editions/offline/listening_history use edition/group/article. Optional publications is 1–8 unique names/issued publication IDs; format is ekt/spoken; edition uses the selectors below. Names such as Trouw/NRC resolve without a prerequisite browse. Content actions require explicit publications, format and edition, or a resolved ID/context; catalogue/subscription discovery can omit them. Unit edition resolves issues, then expands articles when listened to; unit article resolves filtered articles before match one/all. A whole latest paper therefore needs no match all, while “all opinion articles” uses unit article/match all. No implicit format/date/provider substitution. Root type and resolved expansion are returned.

`edition` is one of:

- `{mode:latest|today|yesterday|latest_saturday}`.
- `{mode:exact, dates:[ISO date]}`; 1–8 unique dates, sorted ascending in source order.
- `{mode:previous|next, anchor_date?:ISO date}`; use compatible browse date only if unambiguous.
- `{mode:before, date:ISO date}`; strictly before, only when requested.
- `{mode:range, from:ISO date, through:ISO date}`; inclusive, from ≤ through.
- `{mode:all_available}`; bounded source enumeration, never a promise of a complete historical archive.

Latest uses fresh authoritative online discovery when `access=online_allowed`; offline results may name their cached issue/as-of time but cannot certify it is currently latest. Today/yesterday/exact never mean nearest-available. Failed discovery is not proof of no publication. Candidate issue IDs constructed from calendar patterns are not an authoritative index.

`filters` has only the following fields (all optional, but at least one if the object is supplied):

- `languages`, `genres`, `subjects`, `audiences`, `interpretations`, `voice_types`: 1–10 unique source facet IDs/labels each. Normalize case/whitespace and use actual available facets; do not invent a fixed catalogue vocabulary. `series` is a nonempty source series label, not a promise of known reading order.
- `available_since=month|quarter|year`; catalogue arrival, separate from `publication_year={min?:integer,max?:integer}` (1000–9999, at least one bound; min ≤ max).
- `in_production`, `archive`, `offline_ready`: booleans. Archive here is the catalogue's archive flag, not newspaper archive completeness.
- `listening=unheard|partial|completed`; local Jaapje history. `due_before` is a date (books with local/remote known loan dates only).
- `duration={min_source_seconds?:number,max_source_seconds?:number,allow_estimates?:boolean}`; at least one bound, nonnegative, min ≤ max, estimates false by default. No source duration for text-only issues before synthesis is unknown, not zero. No native duration facet was verified: local filtering must report examined/unknown/incomplete scope.
- `groups`, `exclude_groups`: 1–10 `{label:string,match:exact|prefix}` objects each. Exact matches a returned label/ID; prefix matches normalized whole-token prefix on actual labels, so Opinie/prefix deliberately selects Opinie 17, Opinie 18, etc. Return the resolved labels/exclusions; no fuzzy section guesses. Newspaper unit must be group or article.
- `text={query:string,in:headlines|metadata|full_text}`; query 1–500 chars. Literal normalized token matching, quoted phrases contiguous; not semantic recall. Newspaper unit must be article. Full text searches authorized bodies, never merely spoken-package headings.
- `authors`, `item_types`, `exclude_item_types`: 1–10 unique source labels each; newspaper unit must be article. Authors match normalized full bylines. Type/column status needs source evidence; unknown satisfies neither a positive nor a negative type predicate. Do not infer type from a familiar author. Article-level predicates never select a group and then expand its nonmatching children.

Filters unavailable in a scope return `unsupported_filter` with alternatives, not silently ignored fields. Every result reports `examined`, `matched`, `unknown`, `inaccessible`, source scope/as-of and whether membership is exhausted. Prefix-match expansion and local filtering never silently broaden beyond the requested publication/format/date/collection.

### Access, acquisition, narration and positions

`access=online_allowed|local_only` defaults online_allowed on browse/inspect/listen/library; local_only forbids login, discovery, download and TTS generation. It permits local playback of existing authorized artifacts under the configured offline policy, not a perpetual license claim. Status/control/history never initiate network work. `freshness=prefer_cached|refresh` (browse/inspect only) defaults prefer_cached except fresh online latest discovery; source timestamps/unknown access remain explicit.

For editions/latest, an online request checks the actual source index; prefer_cached is not permission to play yesterday instead. Offline collection/latest means latest stored locally, explicitly labelled as such. An unresolved remote latest request with local_only returns network_required; it cannot claim freshness from an old cache.

`acquire={borrow_if_needed?:boolean,subscribe_if_needed?:boolean}` defaults both false; valid only on listen and library prepare. True requires the user's explicit grant or a standing host policy. “Leen dit en lees het” grants borrowing; newspaper reading alone is not a subscription grant. The flags authorize only the resolved digital target/format, not physical ordering, wishlist mutations or another source. If permission is absent, return the required acquisition and choices before committing. Existing loans/subscriptions are reused. A prepared audio request also prepares its requisite text; no separate text-preparation call is required.

`narration` is one of:

- `{kind:recorded}` for spoken books/weekly issues. Reject voice/text-part overrides; do not change the narrator or synthesize a substitute for a book with no transcript.
- `{kind:tts,profile_id?:ID,voice_id?:ID,parts?:[headline|byline|lead|body|headings|captions|credits],generation?:allow_authorized|cached_only}` for EKT. Parts are 1–7 unique values; default headline/byline/lead/body/headings, in source order with an exactly repeated lead omitted once. Profile/voice IDs come from configured capabilities; profile fixes exact engine/model/style and external-processing/spending policy. Generation defaults allow_authorized but **cannot grant consent** absent user/standing policy; cached_only never generates. No arbitrary prompt/model/provider fallback.

TTS parts select non-overlapping typed source blocks in original source order; body excludes separately typed title/byline/lead/heading/caption/credit blocks. A repeated lead is emitted once, not once as lead and again inside body. Omitted parts remain a declared reading profile, never a claim that the full article was narrated.

Narration defaults to recorded for a pinned spoken form and configured TTS for pinned EKT. This is not a product-form fallback. Changing voice/profile/parts/version cannot transfer a native source timestamp silently; ask for restart or a supported explicit text anchor. Artifact targets pin their original configuration. Cost estimates must not synthesize; unconfigured prices are unknown, not free.

`position` is exactly one of `{kind:start|saved|interruption}`, `{kind:seconds,value:number≥0}`, `{kind:percent,value:number 0..100}`, `{kind:node,node_id:ID}`, `{kind:page,label:string}`, `{kind:path,segments:[1–8 nonempty source labels]}`, `{kind:block,version_id:ID,block_id:ID}`, or `{kind:phrase,text:string≤500}`. Seconds mean source time, not speed-adjusted wall time. Path resolves source hierarchy including repeated chapter names; page requires actual page markers. Text presence does not imply generated-audio alignment. Multiple phrase/path matches return stable choices; unavailable alignment returns `unaligned_audio`, not a guessed seek.

Timer is {kind:off}, {kind:after,seconds:integer 1..86400,from?:now|playback_start}, or {kind:boundary,unit:chapter|article|book|edition}. After defaults from now: a monotonic deadline set at invocation, including resolution, preparation and pauses. Listen's timer belongs to the pending request/new plan, not the old media. An expired request cannot replace old playback or autoplay later. Boundary timers need an actual supported boundary; no invented paragraph timing.

## The eight contracts

### `pl_browse`

Model description: **“Zoek of open Passend Lezen-boeken, kranten, edities en inhoudsopgaven; bekijk plank, abonnementen, wensen en leenhistorie. Geeft stabiele keuzes. Start geen audio en verandert geen lening.”**

`action=show|open|back` required. Show/open accept optional target (defaults browse), `view=items|formats|editions|contents|articles|facets`, `limit` 1–20 (default 5), `include` (1–8 unique: metadata, description, availability, loan, duration, counts, facets, capabilities), access and freshness. They may instead supply a sole `cursor` (plus optional limit) or a sole `list_id` to replay its exact window. No changed query alongside continuation/replay. Back accepts no other fields.

Show does not change browse context; open commits a successfully resolved item/selection and its back-stack entry. Query defaults do not guess a missing publication/format/date. A book title matching multiple variants returns `needs_clarification`, never the highest-ranked result automatically. Opening an explicit multi-item selection opens its list, not a single invented item. Back restores browsing only. Slow resolution commits only if its initiating browse revision is current; otherwise return the useful result with `browse_applied=false`.

Returns resolved target, source/as-of, immutable selection and coverage; choice list `{list_id, items:[{ordinal,id,type,label,metadata,capabilities}], next_cursor}`; requested facets/contents/formats/count units; and actual browse state. A book's metadata can satisfy title/author/description/duration questions without a follow-up inspect.

### `pl_inspect`

Model description: **“Haal samenhangende brongegevens of volledige/gerichte krantenpassages op voor vragen en vergelijkingen. Geeft bewijs, geen eigen samenvatting. Verandert geen afspelen of lening.”**

Required target and include (1–11 unique: metadata, description, contents, lead, body, headings, evidence, access, loan, assets, history). Optional locate={version_id,block_ids:[1–50 IDs]} or {phrase:string≤500} or {context:playing|interruption}; optional question ≤1000 chars valid only with evidence; max_chars 1000–60000 (default 24000), access and freshness. Continuation is {cursor,max_chars?} only, bound to the same version/scope/projection. Max chars bounds returned text, not searched scope or permission to silently omit bodies.

Returns items with requested metadata/loan/assets, source completeness, optional unknown fields and versioned ordered blocks `{block_id,kind,text}`. Evidence adds `{entity_id,version_id,block_ids,quote,publication,edition_date,group_label,source:passend_lezen}` and a public catalogue URL where available; never a signed reader URL. Full-body summaries require complete body coverage/continuation, not question-ranked snippets. Batched targets/sequence support comparing books, dates or NRC/Trouw in one retrieval. Inspect never runs a second summarization model. Ordinary spoken-book audio has no established full transcript: body/quote questions return `no_authorized_text`, while catalogue description remains available. `include=access` with freshness refresh performs a real authorized access check; status's old check is not equivalent.

Loan projection includes current loan dates and source-reported earlier borrowing when available; history adds local progress/completion/bookmarks in the same retrieval. Borrowed is not heard. Access reports actual checks, applicable shared shelf/download limits and provenance; unknown account-wide usage (including other devices/other spoken product types) must not be computed from this module's local downloads or book count alone.

### `pl_listen`

Model description: **“Lees een gekozen boek, krant, rubriek of artikel; speel nu, hierna of achteraan. Lost het doel op, leent/abonneert alleen met toestemming en bereidt volledige lokale audio voor. Netwerkwerk gebeurt in een taak.”**

Required target and mode=play|append|next|sample. Optional position, narration, acquire, access, reuse=prefer_cached|require_cached (default prefer_cached), speed 0.5–2.0, volume 0–1, timer, after_item=continue|stop, skip (unique subset completed/unavailable, default empty), and expected_playback_revision nonnegative integer. Omitted speed/volume use an exact item's saved overrides or its book/newspaper local defaults, not an unrelated tool's last arguments. Alternative arguments are only {confirmation_id:ID} for a previewed composite operation.

- Resolve exact membership and material ambiguity/consent before remote writes or replacing playback. Never borrow all search matches just because the user said one title. A query/sequence can act directly, without prior browse/inspect/library calls.
- Play reserves a pending-request generation at invocation **without replacing/pausing active media**. Resolution can run asynchronously, but stop/new play/cancel can already invalidate that generation; no late resolution may create fresh ownership. Host barge-in may independently have paused old audio.
- Only after resolution, ambiguity/consent checks and a still-valid generation/deadline does play checkpoint/pause old media and commit its new plan, before acquisition/download/synthesis. Preflight failure leaves old state unchanged; post-commit failure leaves it paused, not automatically resumed.
- Prepared audio starts playing only while its generation still owns autoplay. Later stop/play/cancel invalidates that start; pause/barge-in inhibits it until explicit resume. Background preparation may finish and publish an authorized artifact without permission to start it.
- Append/next add to queue/take the next slot but do **not** start an idle player. Target sequence order is preserved. Deduplicate identical source items within the new plan/queued remainder, but never different editions sharing a fragment ID. Report skipped/duplicate/unsupported entries. While replacement is pending, reject conflicting append/next with state_changed instead of losing queue edits.
- Sample uses only an actual source preview for one book; never borrows/downloads a whole book or charges for generated TTS as a hidden preview. Acquire, non-recorded narration and non-start positions are invalid with sample. If source preview access is unverified/unavailable, report that capability honestly.
- Download and extract the whole personal book, verify archive integrity and navigation, then discard the temporary ZIP. For immediate play (including a chapter), validate the requested MP3 before starting and continue checking the other files in the preparation job. Never emit an unchecked file: transitions and seeks wait for validation. A failed or cancelled check stops the affected copy, reports failure and discards it without erasing listening history. Only fully validated books count as offline ready. Library preparation and queue look-ahead wait for full validation.
- EKT source snapshot must be complete for the requested selection; **each article's audio** must be completely generated/validated before it plays. A full edition need not wait for every article's audio: one-article look-ahead is allowed under the same authorization. Bulk offline audio preparation is explicit library work.
- Default after_item is continue for multi-item plans, stop for one item. Native books are one playable item with structural nodes. Default position is saved for one previously listened exact artifact, otherwise start; an explicit start/saved/interruption wins. Saved at completed end does not silently restart.
- Require_cached permits source metadata access but no new audio or text acquisition/generation; use local_only for zero network. No network stream fallback or product/provider substitution. If first/middle item fails and skip unavailable was not explicitly chosen, retain it and the remainder in waiting_for_item; do not mark completed or silently consume it.
- Omitted narration on mixed-format sequences uses each member's format-appropriate configured narration; explicit narration must be compatible with every member or reject before effects. An exact selected range completing does not mark its entire book/edition completed. Returned state includes the active entity/range, parent provenance and navigation_scope.

Returns resolved selection/coverage, effect ledger (including acquisition), plan/queue IDs, actual readiness/source/narration/artifact/position/settings/timer and revisions. `accepted` is not “playing”. Explicit replay of an exact artifact uses that artifact ID as target. Timer/settings accompanying a start are one transition and need no separate control call.

### `pl_control`

Model description: **“Bedien onmiddellijk de lokale lezer: pauze, hervatten, stoppen, navigatie, snelheid/volume, timer, wachtrij of annulering. Wacht niet op Passend Lezen of TTS.”**

Required `command`; optional expected_playback_revision. Only the command's fields are allowed:

| Command | Fields |
| --- | --- |
| pause | None; checkpoint and inhibit pending autoplay. |
| resume | Optional position, limited to saved/interruption; no network. Report pending preparation rather than substituting another artifact. |
| stop | Optional `clear_queue:boolean` default false; stop/checkpoint/invalidate pending autoplay; clear remainder only if explicitly true. Never return loans, forget history or cancel unrelated jobs. |
| restart, undo_seek | None; current exact artifact, or saved pre-seek anchor. |
| seek | Exactly one position, relative_seconds (signed number, nonzero), or step={direction:next|previous|start,unit?:part|chapter|page|article|group|heading|paragraph}. Missing unit uses the explicit local navigation setting. Start means the beginning of the containing current unit, not the previous unit or artifact zero. Reject unsupported structure, clamp numerical seeks and report actual position. |
| replay | Optional `seconds` >0, default 10, max 3600; play preceding excerpt then pause at the preserved original anchor. |
| settings | One or more of speed, speed_delta, volume, volume_delta, after_item, navigation_unit=seconds|part|chapter|page|article|group|heading|paragraph, step_seconds 1–3600, scope=item|book_default|newspaper_default|all_defaults (default item). At least one actual setting, not scope alone. Absolute+relative of the same setting is invalid; absolute bounds as listen, deltas clamp. A named default persists locally for the indicated owner type and applies now only to matching current media; unrelated playback is unchanged. Never change remote player/hardware-master settings. step_seconds requires navigation_unit seconds. |
| timer | Required timer object; replacing/clearing is explicit. |
| skip | No fields; advance within authorized existing plan without marking completed. If next local artifact is not ready, report waiting/preparing; this call does not initiate a new network operation. Existing plan preparation may continue. |
| queue_remove | Required 1–20 stable unique queue_item_ids; remainder only. Unknown IDs conflict before mutation. |
| queue_clear | No fields; remainder only, not current audio. |
| cancel_job | Exactly job_id or scope=all_preparations. The latter freezes all active own-module listen/library preparation jobs at invocation, not future jobs, browsing/inspection or unrelated NRC work. Return per-job outcomes/committed effects and fence late starts. Already playing ready audio is not stopped merely by cancelling preparations; committed loans/artifacts are not rolled back. |

Pause/stop always silence current output even with a stale expected revision; report what actually stopped. Other stale commands have no effect. Controls do no source resolution, login, downloads or synthesis. Silence does not wait for console/model/network I/O. Local structural seeks require their exact artifact/alignment; `pl_listen` handles moving to media that needs preparation. Returns actual current state/changed IDs/capabilities/revision, so a second status call is unnecessary.

### `pl_lending`

Model description: **“Wijzig uitsluitend Passend Lezens digitale leningen, leesabonnementen, wensen of reserveringen. Inleveren is niet een download wissen; stoppen met luisteren is niet een abonnement opzeggen.”**

Required action and target for `borrow|return|renew|wish_add|wish_remove|reserve|cancel_reservation|subscribe|unsubscribe`. Optional expected_collection_revision nonnegative integer. Alternative forms: `{action:reconcile,operation_id:ID}` only, or `{confirmation_id:ID}` only.

Borrow/return/renew apply to exact book/loan identities; subscribe/unsubscribe to publication_form/subscription IDs or queries with unit publication and explicit publications/format, with edition forbidden. A bare publication ID needs form clarification. Wishes/reservations apply to books. List remote state through browse, not this mutation tool. Renew requires actual capability; no covert return/reborrow. No customer-account/payment/physical-CD changes or newspaper-issue returns.

Single explicit unambiguous digital mutation needs no ceremonial preview. Bulk or ambiguous destructive writes return a frozen confirmation plan first. An existing desired state is an explicit no-op result, not a second loan/subscription. Every returned mutation is re-read/reconciled to known remote state before success is claimed. Initial HTTP 403 or HTTP 200 with application error is not success.

Reconcile reads the real remote state for an uncertain earlier operation and updates the ledger; it does not initiate another write. Until reconciled, conflicting work on that target is fenced. Returns per-object before/after state, affected loan/subscription IDs/dates, effect ledger, refreshed collection revision and available next actions; no audio starts and no local copies/history are deleted.

### `pl_library`

Model description: **“Bereid complete lokale boek-/krantkopieën voor of beheer ze zonder afspelen te starten. Leen/abonneer alleen met expliciete toestemming. Download wissen is niet inleveren.”**

Required `action=prepare|refresh|estimate|delete`; target required. Optional `format=text|audio|both` (default audio), narration, access. Prepare additionally accepts acquire. Delete accepts no acquire/narration/access, but may use format to restrict affected local copies. Alternative `{confirmation_id:ID}` only supports a previously bound preview.

Prepare resolves and, only when authorized, acquires missing loans/subscriptions before downloading/extracting/generating. Audio implies requisite text internally; both asks to retain both representations, not another generation pass. Text-only book preparation returns no_authorized_text, not a transcript request. Refresh rechecks source versions and publishes new immutable copies; it is the only request that deliberately regenerates a matching cached rendition. Active versions stay intact. Estimate is audio-only, accepts only TTS narration, fetches relevant authorized text/cache/pricing but **never synthesizes or borrows/subscribes**. Return unknown price as unknown.

For a spoken book without a transcript, format text or both returns no_authorized_text before acquisition/preparation; contents alone are not the requested book text. Retaining recorded audio with its required DAISY navigation uses format audio.

Delete removes only matching local artifacts, not remote lending state or local history. Do not delete active/shared/in-use artifacts: return conflicts and exact scope, never unlink a playing file. Single explicit artifact deletion can complete once; broad deletion first returns a confirmation plan with IDs/bytes. Refresh and estimate reject acquire. No action starts/changes playback or queues. Returns per-item artifacts/completeness/bytes, storage totals, failures, or estimates with source/currency/as-of/cache hits and unknowns. Excerpt artifacts never count as a whole offline book/article.

### `pl_history`

Model description: **“Bekijk of wijzig Jaapjes lokale luistervoortgang en bladwijzers. Geen wijziging van Passend Lezens leenhistorie, leningen of audiobestanden.”**

`action=show` accepts optional target (default all local records), `view=progress|bookmarks|all`, limit 1–20 (default 5), cursor. Query/context resolution here is strictly from stored state; never perform new edition discovery. Cursor excludes a new target/view.

`mark` requires target and `state=completed|not_completed|unheard`. Not_completed removes completion but **preserves progress**; unheard explicitly clears progress/completion for that scope, unlike merely marking unfinished. Marking does not return a loan or stop playback.

Bookmark requires target and optional name (1–120 chars), capturing current/interruption position or a frozen idle selection without invented audio time. Rename_bookmark requires target plus name; delete_bookmark requires target. Those two targets are restricted to bookmark_id or bookmark_name/optional owner_id selectors. Forget requires target and removes only scoped local history/bookmarks/checkpoints; bulk forgetting uses bound confirmation. Alternative {confirmation_id:ID} only executes a previewed history deletion. No arbitrary source text becomes a preference/habit.

Returns records/marks/positions with scope and origin, durable bookmark IDs directly usable as targets, affected IDs and actual history revision. Normal pause/stop/end periodically checkpoint without extra history calls. Ephemeral selections/lists can expire, but saved bookmark plans contain their own durable membership/version references. Exact-copy resume is not rediscovery of tomorrow's latest issue.

### `pl_status`

Model description: **“Geef in één lokale momentopname wat speelt, waar ik ben, wat klaarstaat, welke taken lopen en welke mogelijkheden bekend zijn. Geen nieuwe login, zoekactie of download.”**

Optional include (1–10 unique: browse, playback, queue, jobs, assets, history, lending, capabilities, access, storage; default browse/playback/queue/jobs), target, job_id, operation_id, limit 1–20 (default 5). Alternative continuation is only {cursor,limit?}, bound to the original projection. Target restricts known local scope; queries requiring fresh discovery reject as network_required. Job/operation IDs restrict cached rows, not remote reconciliation.

Returns as_of, selected state areas/revisions, actual current artifact/source position/accuracy, source/wall remaining at actual speed, settings/timer/interruption anchor, queue readiness, bounded jobs/effects, cached lending/access timestamps, storage and capabilities. Unknown duration/access/quota usage stays unknown. Capabilities list configured voices/profiles and unavailable/conditional functions (renewal, transcript, page/paragraph alignment, remote sync, scheduler). Status does not turn a previously valid login into a fresh entitlement check.

Playback projection includes active entity/range and parent provenance, frozen navigation_scope, current node path/ID and source-duration/remaining-time evidence for both current node and whole artifact where known. Default settings are separately labelled from current effective settings. Never present an edition's aggregate remaining time as that of the active article.

## Results, jobs, confirmation and failure

Use the existing provider pattern: successful results are unwrapped objects, not nested in another result field. Shared success fields:

```json
{"status":"ready","operation_id":"op_example","resolved_target":{"selection_id":"sel_example"},"coverage":{"membership_complete":true,"examined":1,"matched":1,"unknown":0,"inaccessible":0,"text_complete":null},"effects":[],"warnings":[],"revisions":{"browse":4,"playback":9,"collection":2,"history":3}}
```

The values/IDs above are illustrative. Status is `ready|partial|accepted|needs_clarification|confirmation_required|unavailable`. Ready says the requested work is complete, not necessarily playing. Coverage distinguishes exhausted membership from body access and returned projection completeness. Continuations are required for an unread body beyond the output budget. A negative full-text answer needs complete searched scope and no unknown/inaccessible bodies.

- **Ambiguity:** needs_clarification includes reason/prompt, stable candidates and no committed user mutation. No top-result guess. Inspecting choices internally does not change browse/playback/lending state.
- **Confirmation:** proposed tool/action/exact IDs/source versions/revisions/count/bytes/remote effects/expiry are frozen in a single-use confirmation_id. Execute by passing only that ID to the same tool after actual user confirmation. Changed scope/state expires it. An `approved:true` boolean or retyped free-form plan is not a substitute. Listen/library composite bulk acquisition can need confirmation even if final playback is a single operation.
- **Effects:** each remote/local effect is `{kind,target_ids,state:committed|not_committed|unknown,detail}`. Borrow may have committed while download failed or playback was cancelled; neither a generic failed flag nor accepted.operation_committed=false may hide that. An uncertain remote write must be reconciled, not repeated blindly. Source download accounting may already be consumed even if the local ZIP fails.
- **Host idempotency:** host invocation identity is trusted call metadata, not an LLM-authored parameter. Re-delivery with the same identity/arguments returns the same operation/job/result; conflicting arguments reject. New requests with overlapping preparations can join safe work, but cannot bypass unresolved remote-write fences. No automatic retry of uncertain writes or chargeable generation.
- **Jobs:** remote discovery/access/extraction, long file validation, download and synthesis return accepted promptly with operation_id/job_id/stage/progress and any already committed effects. Stage is resolving/acquiring/fetching/extracting/downloading/generating/validating/ready; state queued/running/completed/failed/cancelled. Unknown totals remain unknown.
- **Transport:** keep the existing short BLOCKING-handler plus host-event pattern; exactly one FunctionResponse per original call. Completion is a bounded `pl_job_completed` host event with job_id, operation_id, originating call ID and result, delivered after conversational/media output permits, not a second FunctionResponse. No busy-poll loops. This is a proposed integration contract, not a new live acceptance result.
- **Cancellation/races:** stop, barge-in, another play or job cancellation fences late autoplay. Published artifacts and committed loans remain disclosed. Browsing elsewhere is independent. Playback revision is observable state; pending-plan generation is ownership, not just a revision comparison that invalidates the play request's own pause. Timer expiry from now also fences a still-preparing plan.
- **Failure:** `{error:{code,message,retry},operation_id,effects,revisions}`. Code is one of invalid_arguments, authentication_required, access_denied, network_error, source_error, storage_error, quota_exceeded, synthesis_error, output_unavailable, state_changed, outcome_unknown. Retry is never an instruction to blindly repeat a write. Source HTTP 200 requires application-level success and parsed content.
- **Unavailable:** reason is explicit, e.g. expired_reference, missing_context, end_of_scope, edition_absent, availability_unknown, unsupported_filter, wrong_target_type, no_authorized_text, no_download, unsupported_capability, unaligned_audio, source_preview_unavailable, not_offline_ready, policy_required. A scheduler, cross-client sync, book transcript or renewal is not implemented just because an intent exists. Return a supported alternative; never fabricate it or silently replace format/date/provider.

All outputs carry source/publication/format/date/version provenance where applicable, but no credentials, opaque signed URLs, body-wrapper keys or model-selected disk paths. Private storage is host configuration on SSD. Prepared artifacts are validated/immutable and atomically published; recorded book playback requires the complete DAISY book, generated EKT playback the complete current article audio. Preserve personal watermarks and published loan/download restrictions; no stream-file workaround to evade limits. Exact offline retention/remote processing policies are configuration/prerequisites, not rights inferred from file existence.

## Call economy and acceptance

A “call” below is an LLM tool invocation, not the number of provider/browser/decoder/TTS requests or time to first audio. An accepted job's completion event does not require a status-poll call. Ambiguity, genuine consent, explicit estimate-before-generation, text continuation and bound destructive confirmation legitimately add interactions.

| User workflow | Normal calls | Tool/parameters |
| --- | --- | --- |
| Find Dutch thrillers and tell me the first five descriptions | 1 | browse query + filters + include metadata/description + limit |
| Borrow the second book from the spoken list and read at 1.25× | 1 | listen choice target + acquire.borrow_if_needed + speed |
| Read latest Trouw's opinion groups, stop after 20 minutes | 1 | listen newspaper query + groups prefix + timer after/from now |
| Read NRC then Trouw, same explicit date | 1 | listen ordered sequence or publication list + edition exact |
| Borrow this without downloading | 1 | lending borrow |
| Borrow and download without playing | 1 | library prepare + acquire.borrow_if_needed |
| Subscribe to EKT Trouw and read it | 1, if unambiguous/authorized | listen query + acquire.subscribe_if_needed |
| How long, who reads it, can it download, when does my loan expire? | 1 | inspect include metadata/loan/assets/access; no getters per field |
| Summarize or compare the selected articles | 1 plus required continuation | inspect batched body/evidence, then conversation reasoning |
| Resume exactly where I was | 1 | control resume; or listen last_listened for an idle/reprepared item |
| Faster and quieter | 1 | control settings with both deltas |
| Stop and remove the rest of the queue | 1 | control stop + clear_queue true |
| Return this book, keeping unrelated downloads/history intact | 1 | lending return exact loan; no implied deletions |
| Return several books / delete broad offline copies | 2 | relevant tool preview → same tool confirmation_id |
| Resolve an ambiguous title and play the chosen variant | 2 + user choice | first call returns frozen choices; listen list_id/ordinal, no re-search |
| Explicitly estimate TTS cost before deciding to generate | 2 + user decision | library estimate, then listen/prepare |

Do not merge all settings, remote writes, deletion and free-form questions into one giant transaction merely to claim one call. The chosen composites are bounded workflows with the same target and user intent. They disclose partial effects rather than pretending network work is atomic.

## Intent coverage and verification record

The examples file contains a primary route/outcome for **every one of the 142 catalogue IDs**, schema-valid calls, deliberately invalid calls, and stateful specification scenarios. Conditional/unavailable outcomes count as explicit coverage, not implemented functionality. Recommendations/book-plot explanations/image interpretation/scheduling are not invented source operations: recommendations use metadata plus conversation reasoning, ordinary audio-book plot queries lack a transcript, images need actual accessible descriptions, and a scheduler remains outside these eight tools.

Exercised design checks: the canonical schema passed Draft 2020-12 self-validation; a real validator with date FormatChecker accepted all 114 valid calls and rejected all 55 invalid calls. The coverage ledger matched the catalogue's 142 IDs exactly, without duplicates; all eight tool families were exercised and local documentation links resolved. The 22 stateful specification scenarios have valid example references but are **not runtime-executed tests**.

Later implementation acceptance must exercise stale choices, ambiguous variants, no automatic subscription/format substitution, uncertain remote writes, pending stop/timer ownership, complete-book versus per-article preparation and private provenance. It must smoke-test real authentication/source paths, HAL/interruption, exact-model narration and Live declaration projection. The input checks above prove neither these state transitions nor website reliability.

Repository compatibility: task check passed Ruff, strict Pyright (0 errors/warnings), pytest (415 passed; one Google SDK deprecation warning) and the AudioHAL harness (3-second/96000-byte recording and reported tone playback). ALSA/JACK device diagnostics were nonfatal. These existing-runtime checks do not exercise an unimplemented Passend Lezen provider or establish physical audibility.

### Declaration boundary

The JSON Schema file is the canonical **local validator**, not a claim that Gemini Live accepts every $ref/oneOf/conditional keyword unchanged. Runtime integration must reuse NRC's declaration-projection convention for these same eight tool names/descriptions, expose the selector/action rules to the model and validate every call against the canonical schema before semantic resolution. A less expressive model declaration never relaxes host validation or consent. Actual Live declaration acceptance is a later integration check, not exercised by this design.

## Implemented Python integration seam

- `module.service.PassendLezenProvider` requires real `SourcePort`, `NarrationPort` and
  `PlayerPort` instances, an SSD `ArtifactStore` and independent `HistoryStore`.
  `await provider.call(tool, arguments, invocation=Invocation(...))` validates every
  call; `module.validation.declarations()` exposes exactly the same eight names.
  Trusted invocation metadata carries call/idempotency identity, activation and input
  timestamp separately from model arguments.
- `module.source_adapter.SourceAdapter(PassendLezenSource(...),
  download_conditions_accepted=...)` bridges the real authenticated client.
  Personal-download conditions and offline access are explicit trusted host policies;
  neither borrowing consent nor an existing file grants them. Unsupported renewal,
  source previews, formats and source filters return explicit capability outcomes.
  No direct-site/stream/source-substitution route exists.
- `module.daisy_package.prepare_daisy` stages unchanged watermarked MP3s,
  inert source sidecars and a per-file validation gate alongside
  `daisy-playback.json`: ordered `clips` with file clip and cumulative source-time
  ranges, real navigation `nodes`, source SHA256 and duration. It neither concatenates
  nor transcodes books. Selected ranges pass an explicit end to `PlayableMedia`.
- Register `provider.content_players(ContentUnavailable)` with the process content
  host through a `HostLink` adapter. The standalone host is for explicit standalone
  callers/tests, not production process arbitration. Drain the bounded `events`
  queue only when output permits; completions are correlated host events, never
  another FunctionResponse. Call `poll_timers()` from the process clock.
- Before any resume/start, call `provider.apply_preferences(book_speed=...,
  newspaper_speed=..., speech_volume=...)` with trusted canonical preferences.
  Optional `book_speed_state`, `newspaper_speed_state`, `speech_volume_state` preserve
  canonical `explicit|fallback|needs_correction|conflict|unavailable` states; omitted
  state infers explicit for numeric values and unavailable for None. Unreadable or
  conflicting values never become claims of an invalid stored value. Repeating an
  unchanged preference refresh has no output or playback-revision effect.
  Speech/reading uses one shared gain; call `preview_settings(arguments)` to validate
  and calculate normalized absolute settings without effects, persist authorized
  canonical changes, then dispatch absolute values rather than applying a delta twice.
  Different all-default speed baselines require explicit owner clarification.
  Music attenuation is independent.
- History publishes `HistorySnapshot` through `SnapshotPublisher` after commit.
  Rows preserve exact source/artifact/narration identities, source-backed author and
  optional edition version, with correction ID/provenance. Missing metadata stays
  unknown. Snapshots are bounded complete projections of their returned window,
  not commands or authority to rewrite history; consumers reject stale revisions.
  Projection failure cannot block checkpointing. Restore is paused.
- Administrator-only `progress_snapshot()` exposes at most 100 canonical rows with
  a global history revision. `correct_progress(entity_id=..., expected_revision=...,
  state="unheard"|"completed")` uses validated `pl_history` marking and atomically
  binds the exact stored identity/revision. Results are `ok|conflict|unavailable`.
  It records administrator provenance, preserves bookmarks/annotations and performs
  no network, loan, artifact, seek or playback operation. Like voice history marks,
  later real player checkpoints may supersede a correction of the active item.
- Lending writes acquire an uncertainty ledger entry and conflicting-write fence
  before dispatch. Cancellation never implies remote rollback; an uncertain
  dispatched write remains explicitly reconcilable without another mutation.
  Known return/unsubscribe/access denial is retained separately and blocks local
  resume without a new network check.
- Artifact retention defaults to 80% of filesystem usage; configured byte caps also
  count staged bytes before publication. Current/focused/use-leased versions survive
  pressure. Newspaper expiry refuses expired queued/resumed audio and evicts an
  expired playing article only after it finishes. History is never cache data.

Hermetic provider, schema-example, history, artifact, retention and adapter tests
exercise these seams with deterministic fake ports. Actual Live declaration
acceptance, fresh source journeys, complete real-book acquisition and user-present
acoustic qualification remain separate verification gates; no such claims follow
from the Python checks.
