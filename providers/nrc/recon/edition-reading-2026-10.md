# NRC edition reading — re-recon, 19 October 2026

## Decision and scope

Use **dated newspaper editions**, not the live homepage or RSS, as the browsing root. Obtain edition/section/article membership from NRC's edition JSON; obtain article metadata and the NRC audio URL from article HTML. **Playback must consume a downloaded local copy**, never the remote MP3 URL. Offer Gemini `gemini-3.8-flash-tts` as an explicit alternative narration source, using authorized article text.

This deliverable is reconnaissance and implementation requirements, **not a completed voice integration**. No runtime code was changed. The existing Python binding already downloads NRC MP3s; it does not play them through Jaapje or maintain a listening queue. The command/question catalogue is [voice-intents-2026-10.md](voice-intents-2026-10.md); the separate [Gemini investigation](gemini-tts-2026-10.md) records successful authenticated Dutch sentence, NRC excerpt and complete editorial-body synthesis with the exact requested model.

Account management, games, video, podcasts and other non-newspaper features were excluded. Authentication was considered only as an access prerequisite. No purchases, registration, account changes or remote reading-list mutations were performed.

## Evidence boundary

- **Initial anonymous pass:** installed `agent-browser`, session `nrc-edition-recon`; archive/date/page controls, preview/access behavior, edition JSON, article SSR and public MP3s. Its observations are retained below as anonymous evidence, not subscriber conclusions.
- **Authenticated completion:** credentials and the Gemini key were found in the main checkout's **`/home/robert/jaapje/.env`**, outside this worktree. `python-dotenv` loaded them in process; no values or secret-bearing headers were emitted. The earlier worktree-only check was insufficient and must not be read as proof that credentials were unavailable.
- **Subscriber browser:** sessions `nrc-subscriber-recon` and `nrc-subscriber-restored`; successful normal login, `/login-status` authentication/permission check, dated editions, full rendered text, native player controls, PDF download, search and saved-state restoration. No account identity was recorded beyond authentication booleans/permissions.
- **Local/runtime:** real `NRCClient` listing, browser-cookie-seeded authenticated text/download, a separate direct-credential login attempt, file decoding and local-file playback. These are not mocked responses.
- **Gemini trial:** authenticated catalog discovery and exact `gemini-3.8-flash-tts` generation all succeeded; separate machine transcription checks are labelled as such. The earlier anonymous 403s remain history, not a current blocker.

Raw SSR can include many paragraphs even where the anonymous UI permits only a preview. That is **not proof of subscriber entitlement**. The TTS trials used text extracted after a successful subscriber login and a full, unblocked rendered article. HTTP 200, a premium flag, or paragraph count alone cannot establish access.

## Earlier work located and reassessed

Local inspiration: [`api.md`](api.md), [`edition-structure.md`](edition-structure.md), [`content-delivery.md`](content-delivery.md), [`login.md`](login.md), [`selectors.md`](selectors.md), the existing [`module/`](../module), [`spec/`](../spec), and [`mental-model/`](../mental-model). Historical scope/design context also exists in GitHub issues [#4](https://github.com/rbrtrbrt/jaapje/issues/4), [#12](https://github.com/rbrtrbrt/jaapje/issues/12), and [#30](https://github.com/rbrtrbrt/jaapje/issues/30), fetched with `gh`.

The June material is useful history, not a current blanket guarantee. In particular:

- `FRAMING.md`'s text-only/no-media premise is obsolete for this task.
- Eleven weekday section names are not a complete vocabulary for Saturday or historical editions.
- The edition endpoint is **publicly reachable but undocumented/internal website infrastructure**, not a documented public developer API. Anonymous access does not imply a stability guarantee.
- The player component is created lazily on listening: it was absent from both the anonymous preview and the authenticated article before clicking Luister. Discover audio in SSR; do not infer access or missing audio merely from component absence in the settled DOM.
- A preview can contain **two paragraphs**, not just one.
- NRC audio is described by the site markup/path as **TTS**; this recon did not establish professional human narration. Do not promise a human reader.
- “Article has a non-illustration type” is not proof that playable audio exists. Inspect the actual player source.
- An illustration with no meaningful text is not something text-to-speech can repair. Do not invent a description.
- Article publication is **not invariably edition date minus one**: the requested historical edition contains both same-day and previous-day article URLs.

## Initial anonymous browser journeys

### Latest edition and archive

Opening [the digital newspaper](https://www.nrc.nl/krant/) resolved to `/krant/2026/10/19/#101`. Its controls included `Krantenoverzicht`, `Direct naar`, previous/next page, enlarge and downloads. A first-run `Overzicht` tour was dismissed through `Sluit rondleiding`.

Clicking **Krantenoverzicht** led to the observed link `/krant/#overzicht`. The archive offers title, month and year selectors. Current titles were NRC, nrc.next, NRC ochtend, Algemeen Handelsblad and Nieuwe Rotterdamsche Courant; year options ran from 1970 through 2026. Those options establish UI availability, **not guaranteed article-text/audio coverage throughout the archive**. Only NRC was investigated beyond those controls.

Selecting year **2025** and month **September** produced `/krant/2025/09/`, with a selectable **Donderdag 4 september 2025** edition. The month contained 26 edition links and no Sunday dates. Use available-edition membership when resolving dates; do not subtract 24 hours and assume a newspaper exists.

### Saturday 17 October 2026

Clicked **Voorpagina Zaterdag 17 oktober 2026** in the archive. The loaded edition had **68 page records** and **14 section records**. These are viewer records, not a guaranteed count of individual printed leaves: historical records can represent spreads.

Section names in returned order:

1. Voorpagina
2. In het nieuws
3. Cultuur
4. Sport
5. Opinie
6. Achterpagina
7. Commerciële Uiting
8. Weekend
9. Commerciële Uiting II
10. Economie
11. Familieberichten
12. Commerciële Uiting III
13. Opinie & Debat
14. Wetenschap

Selecting **Weekend** changed the location to `#302` and displayed the subscriber access prompt. This verified section discovery/selection and the anonymous access barrier, **not successful subscriber navigation**. The front page linked eight unique editorial articles, several repeated in multiple clipping boxes. Example: the Zelensky story appears on the front page but its web `articleSection` is `buitenland`; there is no separate Buitenland section in this Saturday's section list.

### Thursday 4 September 2025

Clicked the requested date from the actual month grid. The edition had **36 page records**, **12 sections**, and **51 paperheadline records**. Sections, in order: Voorpagina; In het nieuws; Buitenland; Familieberichten; Sport; Economie; Opinie; Achterpagina; Commerciële Uiting; Commerciële Bijlage; Cultureel Supplement; Cultuur.

The frontpage section's six document IDs included only **three article URLs**; the others were newsletter, about and service links. Raw `document_ids.length` is therefore **not an editorial article count**. Advertisements, games, service links and duplicate clipping boxes must not become spoken article entries.

Clicking **Volgende pagina** changed `#101` to `#102`; settled previous/next targets were then `#101` / `#104`. A section page ID is not a simple consecutive physical-page counter. Selecting **Cultureel Supplement** changed the fragment to `#401` and displayed the subscriber prompt.

Clicked the frontpage article about passport scans. Its link carried the return context:

`/nieuws/2025/09/03/de-ict-man-let-soms-niet-op-en-dan-liggen-opeens-honderdduizenden-paspoorten-op-straat-a4904943#/krant/2025/09/04/#101`

The article exposed **Terug naar de krant**, pointing to `/krant/2025/09/04/#101`; clicking it after the hard paywall settled was blocked by the overlay. Return-link existence/target were verified; successful return via that click was not. The article's online headline was “De ict-beheerder…” while the edition box said “De ict-man…”. Keep both edition and online titles; do not identify an article by title text alone.

### Article access and listening UI

For Saturday's `a4939017`, a rendered article initially exposed headings and the **Open ‘luister naar artikel’** button. After paywall processing, the body had `has-paywall`, a visible `paywall--hard`/mask, and only **two paragraphs / 420 characters** in `.googlebot-article-content`. Clicking listen showed the subscriber prompt rather than a functioning audio player. Historical `a4904943` had **one paragraph / 382 characters** in the settled preview. Both JSON-LD records marked `isAccessibleForFree: false`.

The settled anonymous DOM contained no `dmt-audioplayer` for the Saturday sample. A normal fetch of the same article's SSR HTML did contain:

```html
<dmt-audioplayer duration="503"
  src="https://static.nrc.nl/tts/4939017-20261017-114315.mp3">
```

The exact surrounding attributes are omitted. This is the verified extraction location, not an invitation to remove or circumvent the access overlay. Subscriber controls were subsequently exercised in the authenticated completion below. The catalogue still distinguishes site controls from unimplemented Jaapje behavior.

## Rechecked data contracts

| Source | Observed response/use | Constraints |
| --- | --- | --- |
| `GET /de/data/NH/` | 200 JSON array, 10 recent editions, newest first in this sample | Limited recent window; cannot resolve September 2025 from this result alone |
| `GET /de/data/NH/2025/09/` | 200 JSON array, 26 September editions, newest first | UI displayed the month in ascending order; choose explicit ordering |
| `GET /de/data/NH/2026/10/17/` | 200 JSON object: `sections`, `pages`, `paperheadlines`, assets/download metadata | Undocumented website contract; use only relevant editorial fields |
| `GET /de/data/NH/2025/09/04/` | Same observed structural keys for the historical edition | Page/spread layout differs; not a flat article array |
| `GET /de/data/NH/2026/10/18/` | **500**, HTML, despite Sunday being absent from archive | Do not assume a nonexistent date returns 404; distinguish archive absence from a transient server failure |
| Article SSR HTML | JSON-LD `*NewsArticle`; `.googlebot-article-content`; `dmt-audioplayer[src]` | Settled DOM and SSR differ; access must be checked separately |
| `paperheadlines[]` | `document_id`, article ID/type/URLs, print headline, publication time, associated `pages[]` | Metadata may be null; `authors` was null in sampled entries |
| `pages[].boxes[]` | document ID, headline, label, URL, editorial/advertisement type, coordinates | Repeats a document many times; raw array order was not visual reading order |

Observed article JSON-LD types included `NewsArticle`, `AnalysisNewsArticle`, `ReportageNewsArticle`, `BackgroundNewsArticle` and `OpinionNewsArticle`. Existing suffix matching already supports these types. JSON-LD `author[]` avoids duplicated visible bylines. Publication/modification times and web category must remain separate from edition membership and print sections.

A single article/document can appear on the front page and again in another section and on multiple pages. Preserve those occurrences for “what is on this page?” while de-duplicating a whole-edition listening queue by stable article ID. A lead story/reading order cannot be inferred from the first arbitrary clipping box. No publisher-specified universal spoken reading order was established.

Edition-scoped topic/author finding should start from that edition's actual membership; never substitute current website search results without saying so. Topic/author matching needs metadata or authorized full text, not just headline substring matching. Authenticated search/date filtering and title aliases were subsequently checked below; complete historical archive coverage remains unproven.

## NRC audio: download proven

Two files were retrieved using anonymous `curl`, without session cookies:

| Article / edition | MP3 bytes | Probed duration | Format |
| --- | ---: | ---: | --- |
| `a4939017` / 2026-10-17 | 6,046,869 | 503.875918 s | MP3, mono, 44,100 Hz |
| `a4904943` / 2025-09-04 | 7,836,466 | 653.008980 s | MP3, mono, 44,100 Hz |

Both returned **200 `audio/mpeg`** and decoded to completion with `ffmpeg -v error -i FILE -f null -`. A `Range: bytes=0-1023` request for the first returned **206**, `audio/mpeg`, exactly **1,024 bytes**. This proves byte-range support for that source; it is not proof of permanent CDN availability or application-level resume.

Exact historical source: `https://static.nrc.nl/tts/4904943-20250904-144247.mp3`. Retrieve sources from current HTML; do not construct filenames from publication/modification timestamps. The historic source still worked on the recon date, but no retention/expiry SLA was established.

A deliberately type-diverse Saturday survey fetched nine article SSR pages, spacing starts by at least 2.1 seconds. **Eight had a nonempty MP3 source; the illustration did not.** This is a sample, not a site-wide coverage percentage:

| Article | Edition article type | Player duration attribute | Audio source present |
| --- | --- | ---: | --- |
| `a4937180` | reportage | 1,407 s | Yes |
| `a4939059` | analyse | 446 s | Yes |
| `a4937798` | achtergrond | 901 s | Yes |
| `a4938446` | opinie | 597 s | Yes |
| `a4937906` | interview | 1,163 s | Yes |
| `a4939158` | illustratie | — | No |
| `a4939140` | column | 327 s | Yes |
| `a4939114` | nieuwsbericht | 218 s | Yes |
| `a4938507` | profiel | 467 s | Yes |

Availability here means URL discovery, **not nine complete downloads or audible trials**. Player durations are rounded/truncated metadata, not exact sample durations. Some audio URLs reflected later modifications than the Saturday edition: website text/audio is a current online version, **not a proven immutable print facsimile**. Explain that distinction for historical-edition requests.

## Existing module: exercised behavior and gaps

Executed with the repository lock via `uv run --frozen`:

1. `python -m providers.nrc.module list-sections --edition-date 2026-10-17`: returned all 14 sections. Commercial II/III were incorrectly reported `non_editorial: false`; raw document counts were labelled `article_count`.
2. `python -m providers.nrc.module list-articles --edition-date 2026-10-17 --section Weekend`: exit **1**, `nrc.argument`, falsely reporting that Weekend is not a print section.
3. `python -m providers.nrc.module list-articles --edition-date 2025-09-04 --section Voorpagina`: returned three article records, excluded service links; byline and publication fields were empty; all three `has_audio` values were inferred true, not individually verified by this command.
4. Real `NRCClient(cache_dir=<OS temporary directory>).play(article_url=<a4939017 URL>)`: first call returned `download_status: complete`, a local `.mp3` path and `playable: true`; second returned `cached` with the same path. Temporary directory: `/tmp/jaapje-nrc-recon-92_ugqxe/`. No credentials were required in this run.
5. `ffplay -nodisp -autoexit -loglevel error -t 3 /tmp/nrc-a4939017.mp3`: exited **0** with no error output. This exercised a local-file playback process. No human listening assessment, Jaapje `AudioHAL` playback, or voice interruption test was performed.

Code-backed gaps to carry into implementation, **not fixes shipped here**:

- `list_articles()` rejects section names from the very edition that `list_sections()` returns. Derive validation from the selected edition, not a global fixed list.
- Raw section `document_ids` counts include non-articles. Filter/deduplicate actual editorial identities before announcing article counts; separately represent excluded material.
- `has_audio = article_type != 'illustratie'` is an estimate masquerading as a fact. Keep unknown until source inspection.
- `get()` uses premium + `len(body) <= 1` as its preview detector. The observed two-paragraph preview invalidates that heuristic. It checks a session first, so this is a demonstrated detection-design defect, **not a claim that unauthenticated `get()` returned text here**. Authentication success must be checked separately from article entitlement and meaningful editorial text.
- `extract_body()` collects `<p>` only. The authenticated comparison below proves that it drops three section headings, includes a caption and Google promotion, and removes one space at an inline link. Lists/headings require ordered editorial blocks, not paragraph-only narration.
- `play()` downloads a full file before returning; despite older “progressive” wording it is not progressive playback and makes no speaker sound. No queue, stop/pause/seek/resume, voice integration or Gemini TTS path exists.
- Cache identity is only article ID. Any nonempty file counts as cached. Source version changes, partial/corrupt files and content validation are unhandled. `Transport.download()` checks 5xx but not every non-success status before saving, writes directly to the final path, and can leave a partial file. These risks are visible in code; failure cases were not injected in this recon.
- Default `~/.cache/jaapje/nrc` does not establish SSD storage. The production path must explicitly point at the SSD.
- Browser saved-state restoration worked. The module worked with browser-seeded cookies, but its independent `.env` credential login returned `nrc.auth` with credentials that worked in the browser. Current direct-login behavior is not production-ready.

## Authenticated completion using the main checkout credentials

### Login and state persistence

The main checkout was located through `git rev-parse --path-format=absolute --git-common-dir`; its `.env` existed and contained nonempty `NRC_USERNAME`, `NRC_PASSWORD` and `GEMINI_API_KEY`. The file was not copied into this worktree.

Normal browser login used the observed CAS form (`#username`, `#password`, submit button) through an ephemeral encrypted agent-browser auth-vault profile. `/login-status` returned 200 with authenticated identity and permissions including `nrc-nl-premium`, `nrch-archief` and `nrch-digitale-editie-zesdaags`. The actual email/name/cookie values were not printed.

A browser state file was saved under a mode-0700 temporary directory with mode 0600, then used after closing the original browser. A fresh named session again returned authenticated true, archive permission true and no edition paywall. Immediate reuse of the first session name hit an agent-browser EOF transport error; `doctor --offline --quick` passed, and restoration in a different named session succeeded. That CLI error is not an NRC authentication failure. Temporary state and the vault profile were removed after the investigation.

### Edition navigation and full articles

Both requested editions were reopened **as a subscriber**. Saturday's Weekend selection and historical Cultureel Supplement selection opened the newspaper pages without the anonymous access prompt. Actual loaded page images were inspected visually, not just URL fragments.

The viewer is a carousel: selecting Weekend first navigated to `#302`, then settled at `#303`; selecting Cultureel Supplement first reached `#401`, then the centered spread settled at `#402` and the dropdown displayed Cultuur. Do not use an instantaneous hash/selected-option reading as proof that a page transition has finished, or conflate a carousel's centered spread with all visible page occurrences.

The historical frontpage passport article was opened through its edition link, retaining the edition fragment. **Terug naar de krant** successfully returned to `/krant/2025/09/04/#101`, with no paywall. The native player was absent after leaving the article; no continuing cross-page playback or automatic next article was demonstrated.

| Article | Anonymous settled preview | Authenticated rendered body region |
| --- | --- | --- |
| `a4939017`, Saturday analysis | 2 paragraphs / 420 characters | 25 paragraph elements / 8,037 characters |
| `a4904943`, historical reportage | 1 paragraph / 382 characters | 33 paragraph elements / 9,522 characters |

These **raw body-region counts include non-editorial material**, not just narration content. The Saturday cleaned editorial sequence has **22 nonempty paragraphs and three headings**, totalling **7,462 characters** with paragraph separators. Direct editorial P/H2/H3 children were used for this bounded trial; empty paragraphs, image captions, related navigation and the Google preferred-source promotion were excluded. This direct-child rule was verified for this article, not proposed as a universal scraper for every NRC format.

The real cookie-seeded `NRCClient.get()` returned 24 paragraphs and the correct author metadata. Compared with the clean rendered editorial paragraphs, 21 of 22 matched after whitespace normalization; one had a single missing space at an inline link. Its other two paragraph records were a 78-character photo caption and a 110-character promotion. It omitted all three section headings. Consequently, the old assertion that `.googlebot-article-content p` is immediately TTS-ready is disproven.

A more complex historical article, `a4904728`, redirected from the edition's older date/slug to a current canonical URL with the **same article ID**. The rendered region contained 134 paragraph elements, 57 headings, 22 list items and no tables; its native audio metadata was **1,813 seconds**. This establishes that a paragraph-only extraction misses real structure and that a single roughly eleven-minute Gemini output allowance cannot cover every article. It does not establish that all those raw elements belong in narration.

Saturday's Kamagurka `a4939158` was accessible to the subscriber but had **no listen button, no MP3 source and no direct editorial P/H2/H3 blocks**. The body region still contained navigation/promotion material. Access success plus nonempty region text must not turn an illustration into a fake spoken article.

### Native player: actual controls and media state

Clicked **Open ‘luister naar artikel’** on both the Saturday and historical articles. It instantiated `dmt-audioplayer`, with a shadow-root interface and a detached **HTMLVideoElement** at `element.player`. A plain `document.querySelector('audio')` does not find this media object.

The player used the same MP3 URLs found in SSR. On the Saturday article the actual media duration was about 503.83 seconds, versus the integer metadata 503; the historical media reported about 652.98 seconds, versus metadata 652. This differs slightly from `ffprobe`'s file duration and must not be treated as a contradiction or exact alignment map.

Exercised through real buttons/keyboard, observing the media object and accessible labels:

- Clicking Luister started playback; current time advanced and `paused` became false.
- Pause made `paused` true; resume advanced the slider from about 50 to 52 seconds.
- **Ga 30 seconden vooruit** followed by **Ga 10 seconden terug** moved the paused selection from about 30 to 50 seconds.
- The progress slider accepted keyboard seeking: Home then ArrowRight selected exactly one second while preserving pause. End on the historical article selected 652 seconds of its roughly 653-second source.
- Speed button cycle observed: **1.0 → 1.2 → 1.5 → 2.0 → 0.8 → 1.0**. The actual media playback rate matched the displayed label.
- Mute changed the label to **Dempen van geluid opheffen** and the media's `muted` flag; toggling it restored sound.
- Closing the player removed its element; reopening in the same article restored the one-second position and started playback. This is a same-page observation, **not durable cross-restart listening-history proof**.

No native whole-edition queue, next/previous-article control, chapter/paragraph navigation or sleep timer was demonstrated. Those remain local Jaapje requirements, not inferred NRC player features.

The authenticated article's **Downloaden** button was also clicked through `agent-browser download`: it produced a **two-page PDF**, not an audio file. MP3 download for Jaapje comes from the player source; do not mistake the article-download button for that operation.

### Authenticated module and downloaded-copy proof

With cookies imported in process from the private browser state, `NRCClient.get()` and `play()` succeeded against the Saturday article. `play()` returned `download_status: complete` and `/tmp/jaapje-nrc-auth-xpg787c1/audio/a4939017.mp3`. The file was probed, decoded completely, and locally played for three seconds starting at **120 seconds**, without asking the player to stream the source URL. Its format/size matched the earlier public download.

A **separate fresh client**, with `load_dotenv('/home/robert/jaapje/.env', override=True)` and no browser cookie, failed its `get()` login with `AuthError`, code **`nrc.auth`**. The browser had already proved those credentials valid. Code inspection shows that the current helper posts `email/password/service`, whereas the observed browser form uses `username/password` plus a hidden CAS `execution` field. That mismatch is a concrete repair lead, **not a diagnosis proven by a corrected login implementation**. The recon did not change runtime code or misclassify this as invalid user credentials.

### Authenticated search and its edition limitation

Using the site's search field for **paspoortscans** produced the historical article among eight visible global results. The UI offered genre filters, relative publication periods, specific **Van/Tot** dates, and sorting by relevance/newest/oldest. The result includes print/online title aliases; it is not restricted to a selected newspaper edition.

Observed requests used `/nrseek/search/keyword` with `size`, `offset`, `query`, `date_range`, `from_date`, `to_date`, and `sort`. A same-session authenticated request for `query=paspoortscans`, `date_range=specific_date`, dates **2025-09-03 through 2025-09-04**, and `sort=oldest` returned 200 and **one result**, `a4904943`, with publication time **2025-09-03T15:00:43**. Thus a publication-date filter is not an edition-date filter.

Typing dates into the custom datepicker through two automation text-fill formats did not apply the intended range; it reverted to the current date. That UI date-entry path is not claimed verified. The dated backend request used the parameter names observed in the UI's actual requests; no undocumented edition filter was invented. Source text/category/author metadata remain distinct from edition membership.

### Gemini trial and retained listening copies

The configured key and exact **`gemini-3.8-flash-tts`** worked. A Dutch sentence, three-paragraph NRC excerpt and complete cleaned Saturday editorial body were synthesized as validated local WAV files. The full body completed in one request, producing about seven minutes of audio; the separate report records exact timing, bytes, token usage and machine-transcription differences.

The excerpt/full trials use editorial body text, excluding headline and non-editorial inserts. Their durations are **not an apples-to-apples speed comparison** with NRC's entire native recording. Machine transcription found possible word differences in the full copy; it does not establish perfect recitation or replace a human pronunciation/naturalness assessment.

Private copies are retained for the user's comparison, outside the repository: NRC's MP3 at the path above; Gemini WAVs under `/tmp/nrc-gemini-auth-ecdc232v/`. These temporary paths are not a shipped persistent SSD cache or public redistribution of article content.

## Requirements for the Python module and its caller

These decisions describe the requested functioning; they are not additional claims about current implementation.

### Keep the interface edition-first

Reuse the existing `NRCClient` discovery/text/audio seam rather than adding a second scraping convention. Internally hide URL discovery, page-box joins and duplicate clipping handling. Expose sufficient edition/article identity, occurrences, print versus online headline, authoritative access status and source provenance for the caller to answer the catalogue honestly.

Resolve relative dates in **Europe/Amsterdam**. “De krant van zaterdag” means the latest already-published Saturday edition unless an explicit date/week changes it. Confirm the resolved date aloud. For absent dates offer the nearest available issues; do not silently change the date. Date/section/title ambiguity gets a short choice, never an arbitrary article.

Section membership comes from the edition; the online topic category is separate. Preserve the selected edition/page context when opening an article and returning. Define a deterministic spoken order and name it; do not claim it is an NRC-certified visual order. Keep occurrence ordering distinct from article de-duplication.

### Download-first audio, with two real sources

- Default source: **NRC's luisterversie**, discovered from the current article response. A public CDN object is technical accessibility, not an entitlement rule.
- Explicit alternative: authorized article text → **`gemini-3.8-flash-tts`** → a completed local generated-audio copy. No silent model/provider substitution. See the TTS report for the current request schema and dependency issue.
- Never enqueue an HTTP URL directly. Download/generate into a temporary file on the SSD, validate status/type/decode/completeness, then atomically publish a reusable artifact. Persist source URL/version for NRC or text version/model/voice/style/format for Gemini. A nonempty `.mp3` is not sufficient validation.
- Reuse the validated artifact for repeat/seek/resume and offline playback. Failure/cancellation must not promote a partial artifact to complete. Report missing audio separately from unavailable text, denied access, network failure, quota failure and unsupported visual-only content.
- NRC MP3 is compressed 44.1 kHz mono in the samples. Decode compressed audio or parse WAV into signed 16-bit mono PCM, retaining its true source sample rate. The current `AudioHAL.enqueue_audio(pcm_data, source_rate)` resamples to 16 kHz hardware playback; `_play_inline()` applies gain and forwards the source rate. Do not enqueue MP3 bytes/WAV headers or double-resample/mislabel the rate. Feed decoded local files in bounded chunks: the current 50 MB playback buffer drops older queued data on overflow, so queuing an entire long article at once can silently discard its beginning.
- The caller owns local listening state and interaction: selected edition/section/result list and stable ordinals; current article and narration source/version; position in milliseconds; queue/index; playing/paused/stopped/completed state; speed; interruption/resume context. This is local state, not NRC account management.
- Persist a meaningful resume point on interruption/shutdown; switching narration source does not have an exact time mapping. Paragraph-level navigation requires source-text/chunk alignment and must be unavailable for an unaligned NRC MP3 rather than guessed.
- Missing NRC audio may use Gemini only when authorized readable text exists and the selected policy permits it. A cartoon without text must be identified as such, not narrated from an invented image description.
- TTS input must preserve editorial wording and stable block order; summaries, translations and explanations are separate, explicitly labelled generated answers. Long articles need bounded paragraph/sentence chunks and stable voice settings. Do not feed a full edition into one request.

### Answerability, not fabricated completeness

Edition-wide counts, remaining time, “all columns”, author filters and summaries require a known coverage set. Distinguish exact from estimated, unknown from false, and “no matching article in this edition” from “not fetched/access denied”. Cache playback can work offline; new discovery and cloud generation cannot. “Already listened” is local listening history, not a claim to synchronize NRC reading history.

## Remaining prerequisites and acceptance scenarios

The credential/access prerequisites are now satisfied for the exercised subscriber account and exact Gemini model. Remaining limits and acceptance work, **not runtime work shipped by this recon**:

1. Human listening comparison for Dutch pronunciation, naturalness and the machine-flagged word differences. No subjective hearing claim is made. Broad archive/subscription-tier coverage, lists/tables across formats, and durable listening progress still need their own bounded cases; a restored login alone is not proof of all entitlements.
2. Generation streaming, long-article chunk continuity and output-limit behavior. A complete 7,462-character editorial body succeeded; the observed 1,813-second native article illustrates why longer content needs a defined chunk policy. No alternative model was silently selected.
3. Repair module login and editorial extraction, then implement local player/tool integration. Consumer-visible proof must include dynamic sections, correct counts/access errors, source-version changes, interrupted downloads, offline playback, no-audio readable text versus visual-only content, pause/seek/resume and voice interruption. These are proposed acceptance cases, not permanent tests added here.

## Verification record

Runtime/browser/HTTP evidence is listed above. Repository-wide `task check` results are recorded in the provider README. This investigation adds no permanent tests and changes no runtime code. Browser state, ephemeral auth-vault credentials and throwaway probe scripts were removed after verification. Private listening samples remain under the documented temporary directories for the user; they must not be committed or redistributed.

## Primary NRC sources

- [Digital newspaper entry](https://www.nrc.nl/krant/) and its observed archive target `/krant/#overzicht`.
- [September 2025 archive](https://www.nrc.nl/krant/2025/09/).
- [Saturday edition](https://www.nrc.nl/krant/2026/10/17/), [its JSON](https://www.nrc.nl/de/data/NH/2026/10/17/).
- [Requested historical edition](https://www.nrc.nl/krant/2025/09/04/), [its JSON](https://www.nrc.nl/de/data/NH/2025/09/04/), [month JSON](https://www.nrc.nl/de/data/NH/2025/09/).
- [Recent edition JSON](https://www.nrc.nl/de/data/NH/).
- [Saturday audio sample article](https://www.nrc.nl/nieuws/2026/10/16/zelensky-drukt-zijn-europese-vrienden-aan-de-borst-als-wij-vallen-zullen-twintig-miljoen-oekrainers-naar-europa-komen-a4939017).
- [Historical audio sample article](https://www.nrc.nl/nieuws/2025/09/03/de-ict-man-let-soms-niet-op-en-dan-liggen-opeens-honderdduizenden-paspoorten-op-straat-a4904943).

All observations are dated to this run. No distribution rights, publisher API support, complete archive coverage or indefinite audio retention are inferred from successful HTTP requests.
