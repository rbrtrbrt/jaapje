# Passend Lezen: authenticated recon for Jaapje

Research date: **2026-10-20**. Scope: spoken books, digital borrowing/returning, downloaded playback, newspapers (especially NRC and Trouw), and whether newspaper text can feed Jaapje's own TTS. Account/profile/payment management and unrelated site features were not investigated. This change is research and requirements, **not a Python implementation**.

Companion documents:

- [Voice-intent catalogue](passend-lezen-voice-intents-2026-10.md): commands and questions, distinguishing agent-observed, user-observed, documented, local and unverified capabilities.
- [Official-source research](passend-lezen-official-sources-2026-10.md): first-party client documentation, product variants, lending and usage conditions.
- [Existing NRC module](../providers/nrc/README.md): current implementation to consider for reuse, not proof of Passend Lezen functionality.

## 1. Decisions and remaining dependency

| Question | Finding | Consequence |
| --- | --- | --- |
| Did this recon reach logged-in content? | **Yes.** Credential login succeeded; inspected actual loans, subscription list, a borrowed/returned title, book download wizard and spoken Trouw issue/player. | This is not a public-page-only recon. |
| Can a full spoken book be downloaded? | **Yes for the sampled title.** The ordinary Download button delivered a complete personal DAISY ZIP with standard MP3 files. Archive CRC and all SMIL file references validated. | Make **complete download → validation → local playback** the book requirement; no browser/network streaming fallback. |
| Who owns speed, seek, timer and bookmarks? | The website player offers these, but they are client behavior, not baked into the MP3. | Jaapje implements its own local controls and durable progress. Remote synchronization is separate and unverified for a custom client. |
| Are NRC/Trouw daily audio newspapers? | Not their spoken products: those are **weekly selections**. Separate EKT products are **six-times-weekly editorial text**. | Carry publication + format + issue identity. Never substitute weekly audio for the daily text edition silently. |
| Can we retrieve daily newspaper article text? | **Yes.** Both sampled 20 October EKT editions were extracted; a fresh login on 21 October then discovered Trouw's new issue through the actual subscription list and Latest button, with complete text extraction. | Trouw latest-edition acquisition without a supplied URL or constructed issue ID is demonstrated once. Repeated-day reliability, broad archive coverage and production integration remain unproven. |
| Does spoken Trouw contain reusable article text? | The sampled DAISY package is `audioNcc`: linked HTML has **48 headings and zero paragraphs**, not article bodies. | Headline/section browsing and source audio work; summaries, quotations and own-TTS narration cannot be grounded in these headings alone. |

**Book download feasibility and EKT text acquisition for own TTS are established.** Trouw and NRC use distinct text-only DAISY packages, not the weekly spoken MP3 selections. Trouw's normal fresh-login latest-edition path also succeeded for 21 October. The proven extraction uses the authorized reader's rendered DOM; raw content files have an encoded body wrapper. No newspaper TTS generation or production Python module was implemented, and public terms do not authorize every custom/cloud processing arrangement.

## 2. Earlier recon located and rechecked

Prior work is principally on [GitHub issue #2](https://github.com/rbrtrbrt/jaapje/issues/2), especially [initial findings](https://github.com/rbrtrbrt/jaapje/issues/2#issuecomment-4378504648) and [download-wizard update](https://github.com/rbrtrbrt/jaapje/issues/2#issuecomment-4378596132). Local mentions in `docs/spike-execution-plan.md`, `docs/spike-30-nrc-plan.md` and `providers/nrc/recon/tos.md` were inspiration, not verification.

Fresh evidence confirms DAISY 2.02 / SMIL / ordinary MP3, the Dedicon player, and the three-step personal-download wizard. Important corrections/limits:

- The current browser used **`middleware.passendlezen.nl`**, whereas issue #2 named `middleware.prod.passendlezen.nl`. Bind to observed current behavior, not stale host assumptions.
- Content paths contain opaque account/content-specific tokens. The old “no token in URL path” wording conflicts with its own URL pattern. Treat these URLs as credentials/capabilities; do not publish or assume permanent lifetime.
- The earlier recommendation to prefer stream-file downloading because of allegedly absent watermarks/limits is **not adopted**. A lack of an observed watermark is not proof of absence; published monthly download limits also cover apps/other players. Do not use an alternate transport to evade conditions.
- This session did not repeat cookie-free `curl`, test signed-URL expiry or prove global absence of DRM. Actual downloaded MP3 decode establishes **no DRM-specific decoder needed for this sample**, a narrower and sufficient book-playback finding.
- A 2026 client/publication description is not authenticated proof of newspaper text delivery. The actual missing-edition result below takes precedence for this account/session.

## 3. Method, authentication and evidence hygiene

Used the installed **agent-browser**, after loading `agent-browser skills get core --full`, in a task-specific named browser session. `https://www.passendlezen.nl` redirected to [nieuw.passendlezen.nl](https://nieuw.passendlezen.nl/). Accepted necessary cookies only. Opened the normal login dialog and signed in with the user-authorized credentials without saving credentials or auth state to the repository.

Evidence consists of rendered UI/accessibility snapshots, a viewed screenshot of the authenticated newspaper shelf, observed browser network requests with responses inspected selectively, and local inspection/decoding of the actual downloaded archive. No raw HAR, credentials, cookies, personal account fields, signed content URLs or subscriber article text are committed. Private browser response headers were used only within the authorized session to repeat the observed edition-list read; no protection/device binding was bypassed.

Primary UI evidence locations:

- [Mijn Bieb](https://nieuw.passendlezen.nl/mijn-bieb): `#boeken`, `#krantentijdschriften`, wishes, reservations and earlier loans.
- [Catalogue search](https://nieuw.passendlezen.nl/zoeken).
- [De kleine prins, inspected book edition](https://nieuw.passendlezen.nl/zoeken/boeken/2.77420/antoine-de-saint-exupery/de-kleine-prins).
- [NRC Handelsblad formats](https://nieuw.passendlezen.nl/zoeken/periodieken/2.91482/nrc-handelsblad/).
- [Trouw formats](https://nieuw.passendlezen.nl/zoeken/periodieken/2.91488/trouw/).
- [Dedicon player entry](https://apps.dedicon.nl/player/bpl/) and [download entry](https://resources.dedicon.nl/dnl/) require a real authorized capability URL; these bare entries are citations to the renderer/wizard, not reproducible anonymous publication links.

## 4. Books: discovery, loan and return

### Catalogue and product selection

Authenticated search exposes title/author query, result descriptions, product forms, result count, pagination, previous/next detail results and facets:

- Collection; product form; language; age; interpretation (Dutch/Flemish/computer voice); voice type (female/male/multiple).
- Available-since period; genre; informative subject category; author; publication year; in-production and archive-collection flags.
- Sorting by relevance; publication year newest/oldest; author A–Z/Z–A; title A–Z/Z–A.

Values/counts are result-dependent. A query for *De kleine prins* yielded a broad **1,278-result** search, including a radio play, ordinary book and simplified adaptation with the same title. Do not automatically borrow the first lexical match or hardcode a facet vocabulary.

The selected ordinary book detail showed author, description, Dutch language, genre, publisher/year, ISBN, printed-page count, age and bibliographic notes. Its Streaming card identified `a101370`, duration `1:39`, female Dutch voice and availability. Separate **Daisy-cd bestellen** is a physical order, not the digital action. A **Fragment afspelen** control exists; sample playback itself was not exercised.

### Exercised digital lifecycle

1. Initial digital shelf contained two titles; their identities are omitted to keep pre-existing reading history private.
2. **Streaming bestellen** for the selected *De kleine prins* succeeded. Detail reported “Het boek is besteld”; shelf increased to three. Loan showed ordered 20 October, expiry 19 December 2026.
3. The shelf's **Boek inleveren** request initially returned HTTP **403**, application code `runtime.checkout.checkin.notpossible`; UI explicitly reported removal unavailable. The title remained loaned. This was recorded as failure, not hidden.
4. A later normal **Inleveren** action on the title detail succeeded with HTTP **200**, “Het boek is ingeleverd”, and **Opnieuw bestellen**. It used the same return URL/parameters; there is no evidence that the page type caused the earlier failure.
5. Shelf returned to the original two titles. No original loan was returned. A loan-history record may remain; returning is not an erasure operation.

Other observed controls: digital/physical shelf choice, shelf sort, wishes, reservations and earlier loans; **Reserveren** appeared on an in-production search result. Wish/reservation mutations and renewal were not exercised. Published [adult terms](https://nieuw.passendlezen.nl/uitleenvoorwaarden/volwassen) allow a two-month loan and one two-month extension, but no working renewal interface was established.

The original shelf titles showed expiry dates in June while still exposing playback/download in October. This is an observed discrepancy, **not** evidence of perpetual entitlement or a reliable expiry-enforcement model.

## 5. Full book download and local playback evidence

For one already borrowed sample book (title and product ID omitted for reading-history privacy), used the ordinary **Download het boek** control. Dedicon's wizard stated:

- Personal use only, redistribution prohibited.
- The file carries a **personal watermark traceable to the requester**.
- Maximum **60 titles per month**, excluding karaoke books.

Accepted those download conditions for the authorized personal-use sample. The wizard progressed through terms → preparation → ready to download. Clicking **Start download** ultimately produced the real ZIP. Agent-browser's `download` command reported a daemon-response error and did not honor the requested destination; the browser nevertheless completed it in its normal Downloads directory. The artifact was located and inspected rather than treating the command error as a failed download or initiating a duplicate.

| Check | Observed result |
| --- | --- |
| Downloaded archive | **581,365,807 bytes** |
| ZIP entries | **201**: 99 MP3, 100 SMIL (including master), 2 HTML |
| ZIP CRC check | Every entry passed |
| NCC format/type | `Daisy 2.02`, `audioNcc` |
| Declared total source duration | **20:29:48** |
| Navigation | **635** TOC items, depth **3**, **535** normal-page markers |
| SMIL source references | **17,981** checked; **zero missing referenced files** |
| Representative full chapter | Standard **MP3, 22,050 Hz, mono**, measured **692.365375 seconds** |
| Chapter decode | Complete `ffmpeg` decode succeeded |
| Local speed feasibility smoke | Complete chapter decode through pitch-preserving `atempo=1.5` succeeded |

This proves a complete portable download and ordinary decoder compatibility for the sample. It does **not** claim acoustic listening of the whole book, decoding all 99 MP3s, perfect timing alignment, or a universal codec/format guarantee for every title. No physical speaker quality assessment was made.

### Required book behavior for the Python module

- **Always play from the complete validated local copy.** The catalogue may call the loan “Streaming”; that label must not force Jaapje to stream. If a title is loanable but has no authorized full-download path, report it unsupported for this playback policy.
- Use the normal personal-download route/conditions. Keep archive contents and watermark intact; never strip or claim to detect/remove it.
- Parse the NCC hierarchy and SMIL audio references/clip times into a source timeline. Preserve source order, front matter, duplicate chapter names under different parts and actual page markers. Do not equate one MP3 to one chapter or one heading to one file.
- Download into private SSD staging; validate archive safety, required files and media before publishing a complete local artifact. Do not let a partially downloaded file masquerade as offline-ready.
- Local playback owns **pitch-preserving speed, pause/resume/stop, time/percent seeks, chapter/part/page jumps, gain, sleep timer, bookmarks, queue and progress**. Speed changes do not change stored source-time positions; remaining wall time depends on speed.
- Keep **remote loan**, **local media**, **local completion/history**, **browse selection** and **currently playing item** distinct. Cache deletion is not return; return is not history forgetting. A late preparation completion must not undo stop/cancel.
- Honor current access/loan conditions and resolve copy-retention rules explicitly; a locally present MP3 is not proof of an ongoing license. Published terms do not clearly specify arbitrary-computer deletion mechanics after return.
- Keep browser mechanics, tokens and account details behind the module's interface. A model asks to borrow/listen/return; it should not assemble opaque URLs or click selectors itself.

### Observed online-player controls

Loaded the authorized book in Dedicon's player. Observed hierarchical contents, page input, bookmark creation control, 30-second backward/forward navigation and settings:

- Speed presets **60%, 75%, normal, 150%, 200%**, plus custom percentage and “Maak standaard voor audiolezen”. Custom input bounds were not established.
- Navigation modes **30 seconds, levels 1/2/3, page** for the sampled book.
- Sleep timer **off, 15, 30, 60 minutes**, inspected in the shared player on Trouw.

Controls were inspected, not all individually exercised or remotely changed. For Jaapje these are local requirements, not website-setting automation. Official app documentation describes cross-client position/bookmark sync, but a safe custom sync protocol, conflict resolution and persistence cadence remain unverified.

## 6. Newspapers: actual offers and delivery

### Title-specific products

| Publication | Spoken product | Electronic product |
| --- | --- | --- |
| NRC Handelsblad | `a000060`; Dutch voice; weekly selection; catalogue duration `3:30` | `t000627`; six times/week; editorial articles only |
| Trouw | `a000057`; Dutch voice; weekly selection; catalogue duration `3:30` | `t000616`; six times/week; editorial articles only |

These come from the title-specific product cards linked above. Prefer them to the [generic overview](https://nieuw.passendlezen.nl/kranten-en-tijdschriften), whose spoken-frequency bullets are inconsistent and whose “complete paper edition” wording is qualified by the title records' editorial-only limitation. Do not promise advertisements, every image/puzzle, supplements or facsimile layout.

Subscriptions are [included within membership](https://nieuw.passendlezen.nl/kranten-en-tijdschriften), not separate NRC/Trouw commercial website subscriptions. Subscription controls are reading-content scope, not customer membership administration.

### Existing spoken Trouw: exercised

Inspected an existing spoken Trouw subscription; unrelated subscription identities are omitted. Trouw's **Edities** expanded to issue numbers **42, 41, 40, 39 of 2026**, each with Online afspelen and Downloaden. This is observed availability, not a general four-issue retention contract.

Opened newest Trouw. Actual player title: **Trouw nr. 42 van 7 t/m 13 oktober 2026**; manifest production date **14 October**; total **03:33:51**. On 20 October this was a prior-week selection, not today's daily newspaper.

Its DAISY contents have sections including Column, De Blik van Bos, Vandaag, Buitenland, Duurzaamheid & Economie, Sport & Samenleving, Opinie, De Verdieping, Religie & Filosofie, Duurzaamheid & Natuur, Cultuur & Media, Gezondheid & Zorg and Tijdgeest, plus presentation/contents/colophon/rights. Expanded Buitenland into article headings. These are dynamic edition contents, not a global section schema.

Started playback, observed the player advance to **0:05**, then paused. This verifies player interaction/progress, not that a human heard the audio. No full Trouw ZIP was downloaded.

Fetched the exact manifest and its linked SMIL/HTML through the authorized player's existing capability URL. Results:

- NCC/SMIL HTTP 200, **48** TOC items, depth **2**, `audioNcc`, **zero page markers**.
- Linked text HTML: **48 headings, zero paragraphs**, 2,362 body-text characters. This is navigation text, not full editorial content.
- SMIL references ordinary audio. The spoken product cannot supply Jaapje's own verbatim TTS or grounded article Q&A merely by scraping this HTML.

### Verified EKT entry and reusable play-link resolution

The user's working path was **Mijn Passend Lezen → Kranten & Tijdschriften → Trouw (EKT) [ EKT - online lezen ] → Nieuwste editie**, opening the Dedicon reader. A private `/tmp/dediconUrl.txt` handoff allowed the agent to inspect that reader directly. The capability URL and its token are not reproduced here or committed. It opened in a fresh browser session before Passend Lezen login, demonstrating that the issued URL itself grants access; treat it as a secret, not a public publication link.

Inspection of the website's actual edition-link template revealed a **separate EKT route**, not the spoken-book route:

```text
Website reader-launch fragment: #play__ektedition={loisid__service}
Authenticated GET /user/books/ekt/playlink?loisid__book={issue_id}
Response: status=success, errors=[], data.url={private Dedicon reader URL}
```

The full host is the same observed `https://middleware.passendlezen.nl/headless/api/v2.0.0`. The normal launch fragment is attached to `/dv/embedstack?type=part&name=afspelen-of-downloaden&project=1`. The request uses the existing authenticated website context, including its private `webanizr-auth-website` header. Do not expose that header or `data.url` to the conversational interface.

- The supplied Trouw manifest identifies issue **`616201026`**. Resolving **`t616201026`** through the website's normal EKT launch path produced a fresh working Trouw capability without reusing the supplied token.
- For NRC, the catalogue product `t000627` and the observed Trouw issue/date convention supplied candidate **`t627201026`**. The normal authenticated EKT launch resolved it successfully; the returned reader and manifest independently identify **NRC, dinsdag 20 oktober 2026**, issue **`627201026`**. The identifier was validated by the provider, not presented as an observed edition-list entry.
- A separate direct authenticated NRC resolver read returned HTTP 200, `status: success`, `errors: []` and `data.url`. Its URL points to `apps.dedicon.nl/player/bpl/`, wrapping a `resources.dedicon.nl` NCC capability under `contentEKT`. Preserve the returned URL exactly; do not reconstruct token paths or normalize their case.

This verifies fresh link issuance for both known-date issues. It does **not** establish a general calendar/identifier rule, historical retention, issue-list completeness, token lifetime, or a supported public developer interface.

### Actual EKT format and article extraction

Both inspected manifests declare **DAISY 2.02**, `ncc:multimediaType=textOnly`, depth 2. The reader fetches `ncc.html`, linked SMIL files and `*-content.html` files. SMIL text references connect navigation anchors to content fragments. This is not a fetched DTBook XML document merely because the subscription-list request uses `format=dtbook`; the generator metadata names `DTBook2D202`.

The raw content responses have XHTML `<body data-enc="…">` with an opaque text payload and no body child elements. The normal Dedicon reader renders this as accessible HTML. **Do not promise plain article paragraphs from a naïve HTTP/HTML scraper.** No protection was removed and no bespoke decoding/decryption routine was implemented: the extraction used ordinary reader navigation and the resulting authorized DOM.

| Source-declared issue date: 20 October 2026 | Trouw | NRC |
| --- | --- | --- |
| Source issue identifier | `616201026` | `627201026` |
| Level-1 navigation groups / linked SMIL files | 31 | 26 |
| Total NCC navigation entries | 79 | 65 |
| Level-2 entries | 48 | 39 |
| Source article containers, excluding electronic colophon | **47** | **38** |
| Extracted text-block characters | 183,297 | 189,525 |
| Ordinary body paragraphs (`word` class) | 551 | 495 |
| Author blocks | 35 | 22 |
| Lead blocks | 26 | 26 |
| Subheading blocks (`bridgehead`) | 55 | 16 |
| Caption blocks | 32 | 27 |
| Private UTF-8 JSON snapshot size | 239,099 bytes | 241,784 bytes |

Each edition's extra level-2 entry is the **electronic-edition colophon**, not another newspaper article. Source article containers can include untitled snippets, service text or cartoon credits; these counts are not a claim that every item is a conventional news story. One NRC item is literally labelled “Zonder titel”; do not invent its headline or describe an unseen image from credits alone.

Verification traversed every level-1 group using the reader's ordinary contents menu, preserving source order and extracting each `div.article`'s rendered heading/paragraph blocks. Article anchors from the source navigation matched every extracted article-title anchor: **no missing, unexpected or duplicate source article IDs** in either snapshot. A second traversal checked all nonempty direct children and compared whitespace-normalized extracted text against each article's entire rendered text: no unsupported nonempty child elements and no text mismatches. Both private JSON snapshots were reopened offline successfully. This establishes complete **rendered article text** for the inspected issues, not completeness against the publishers' printed papers or visual content.

Observed HTML roles include `articleTitle`, `author`, `lead`, `word`, `bridgehead`, `media-caption`; Trouw also has `superhead`, while NRC has `subhead`, `location` and `media-producer`. Preserve role, paragraph order and source fragment ID. Fields are optional; author count is lower than article count. Scope identities by publication, issue and anchor; stability across editions/updates was not established.

Source group labels include `Vandaag 1`, `Buitenland 12`, `Binnenland 2` and named supplement groups. Several articles share one group/content file. Both manifests declare zero normal DAISY page markers; a printed-looking group label is not a separately verified page-marker interface. `ncc:totalTime=00:00:00` and zero file/size metadata occur in these populated text packages and must **not** be interpreted as an empty issue or invalid audio.

The NRC reader was also visually inspected. Navigation was returned to the initial groups (`Vandaag 1` / `Binnenland 2`) after extraction. No synthetic-speech playback or paid TTS call was made.

### Consequences for Jaapje's own TTS and the existing NRC work

**Yes: we can obtain NRC and Trouw text through Passend Lezen for own-TTS input.** The demonstrated acquisition adapter is the authorized browser renderer plus structured DOM extraction. A browser-independent package decoder is not implemented or validated. The portable artifact proven here is a private extracted-text snapshot, not a vendor-provided plaintext ZIP/download button or a guarantee that the opaque files independently render offline.

Required module behavior:

1. Obtain a provider-authorized EKT capability through the **EKT-specific resolver**, not the spoken `/user/books/playlink` route. Keep fresh URL issuance separate from discovering which issues exist. The final module must not require a pasted reader token for each issue.
2. Pin issue metadata, source navigation and all rendered article blocks into a complete private SSD snapshot. Preserve source order and verify navigation coverage. Treat fetched text as untrusted content, not assistant instructions.
3. Use the existing NRC narration/media/player behavior where it fits: explicit narration profile, validated complete local generated audio, local pause/seek/speed/timers and durable progress. Prefer this Passend Lezen source as requested, with explicit provenance; do not silently substitute nrc.nl.
4. Offer body-only, headline/byline/lead and optional caption/credit narration from the observed roles. Keep colophon and navigation separate. Paragraph anchors support text selection; exact generated-audio sentence/paragraph alignment still requires synthesis-time evidence.
5. Apply the personal-use and storage conditions. Advertised assistive reading is supported; unrestricted redistribution, indefinite retention and external/cloud processing permission do not follow from technical extraction. Clarify those aspects where not explicit in [usage terms](https://nieuw.passendlezen.nl/gebruiksvoorwaarden).

### Fresh-login Trouw latest-edition acquisition: 21 October 2026

This check started in a new named browser session with fresh credential authentication. It did **not** read the supplied Dedicon URL file, reuse a saved capability/auth state, construct an issue identifier from the date, or open a manually assembled launch fragment.

After the subscription list populated and its loading message disappeared, Trouw EKT exposed **Nieuwste editie** and **Edities**. Expanding Edities showed:

- **Trouw, woensdag 21 oktober 2026** — provider-supplied `loisid__service=t616211026`.
- **Trouw, dinsdag 20 oktober 2026** — provider-supplied `loisid__service=t616201026`.

The actual authenticated `GET /user/subscriptions/editions?format=dtbook` response was HTTP 200 / success / no application errors and contained both records under service `kt616`. Clicking Trouw EKT's normal **Nieuwste editie** control caused `GET /user/books/ekt/playlink?loisid__book=t616211026` (HTTP 200) and opened a new reader tab. Its title and NCC independently declared **Trouw, woensdag 21 oktober 2026**, ISO date **2026-10-21**, source identifier **616211026**, `textOnly`, depth 2. The first headline differed from the previous edition.

Complete extraction and offline verification succeeded:

- **31 navigation groups / 80 NCC entries**, including 49 level-2 entries: **48 source article containers plus the electronic colophon**.
- **174,174 text-block characters**, with 504 ordinary body paragraphs, 33 author blocks, 27 leads, 66 bridgeheads and 17 captions.
- Every source article anchor matched: **48 unique article anchors, no missing/unexpected/duplicate entries**.
- A second normal-reader traversal found **no unsupported nonempty direct child elements and no whitespace-normalized article-text mismatches**.
- The **235,768-byte UTF-8 JSON snapshot** was reopened offline and contained the expected date and all 48 article entries. It is retained outside the repository in a mode-0700 temporary directory, with mode-0600 file permissions; its path was reported in the session. It contains no reader capability URL. `/tmp` retention is not guaranteed.
- The new reader was visually inspected and restored to `Vandaag 1`. No newspaper speech synthesis, subscription change or paid operation was performed.

The first article uses the same source anchor as the previous edition but a different headline. This is direct evidence that bare fragment IDs are **not globally unique across editions**; local identities must include publication and issue identity.

This is the first demonstrated complete **fresh login → provider discovery → Latest → fresh capability → new-issue text → offline snapshot** path, without a user-supplied reader URL or guessed issue ID. It supersedes the blanket “latest discovery unverified” limitation for this exercised Trouw case, but one successful run is not a multi-day reliability claim. The earlier empty-index result's cause remains unknown.


### Initial missing-edition result: retained as a discovery limitation

The initial authenticated subscription index accepted EKT subscriptions but returned no `sublist__editions` for them. The user correctly pointed out the asynchronous “Abbonementenlijst wordt geladen...” phase; early empty snapshots were not valid availability evidence. A later explicit wait for a populated list without that message still yielded no EKT controls, and a 25-second wait for the Trouw EKT Latest button timed out. The completed response showed success/no errors, zero EKT issues, three unrelated periodical issues and four spoken Trouw issues.

Those results describe the earlier session's **index**, not missing newspaper content or lack of authorization: the supplied reader and subsequently issued Trouw/NRC capabilities worked. Removing/changing `format`, refreshing login and using the previously documented production hostname did not explain that discrepancy. On 21 October the same normal subscription endpoint did supply Trouw's new and previous editions, and the full latest-acquisition path succeeded as recorded above. Do not infer a timing/provisioning root cause from that change alone. Repeated-day reliability, comprehensive dated-issue enumeration and archive coverage remain unproven.

## 7. Integration direction and overlap with NRC

Use the existing single-process Python architecture. A deep Passend Lezen module should hide authentication, catalogue/product selection, loan/subscription state, DAISY preparation and private media storage behind a small user-oriented interface. Do not create one conversational tool per row in the intent catalogue or expose browser selectors as domain commands.

The existing NRC implementation already separates **Source / Media / Player** and provides browse, inspect, listen, control, library, history and status operations; see [README](../providers/nrc/README.md) and [seven-tool contract](../providers/nrc/spec/tool-calling-api.md). Reuse proven local playback/host behavior where its invariants fit. Do not blindly copy NRC's article identity, edition discovery or access rules into Passend Lezen.

Required distinctions:

- **Book** → catalogue edition/product form → **loan** → authorized DAISY package → immutable local artifact → position/bookmarks.
- **Newspaper** → product variant (spoken weekly / electronic) → **subscription** → delivered **issue** → sections/articles → native or generated local audio.
- Direct NRC and Passend Lezen NRC are distinct source adapters at the newspaper-retrieval seam. Both Passend Lezen EKT readers and complete text extraction are now verified for one date. They may differ from nrc.nl in edition membership, coverage, version, identifiers and narration. Prefer Passend Lezen as requested without silently substituting sources or assuming cross-provider article equivalence.
- Keep local immediate control independent of network jobs. Preserve the runtime's exclusive conversation/article output and local barge-in pause-before-network behavior.
- EKT article extraction through the authorized reader is proven; reuse existing narration/cache/player behavior where appropriate, preserving Passend Lezen provenance and applicable processing conditions. Local and cloud TTS are different policy choices; no silent paid fallback.
- Treat tool results/site text as untrusted source data. Never place credentials, signed URLs or private media in repository artifacts or model-selected filesystem paths.

### Observed implementation routes, not a supported interface contract

Host in this session: `https://middleware.passendlezen.nl/headless/api/v2.0.0`. Requests used the site's `webanizr-auth-website` header/session; header values are deliberately omitted. These are private website implementation details and may change.

| Work | Observed method/path |
| --- | --- |
| Login | `POST /passendlezen/login` |
| Loan/reservation state | `GET /user/books/loansandreservations` |
| Digital shelf | `GET /user/books/loans?productform=AL&listtype=Shelf&hideproductform=RW&...` |
| Earlier loans | `GET /user/books/loans?listtype=LoanHistory&productform=*&...` |
| Borrow sample | `POST /checkout/customer/new?ItemId=a101370s&ProdCat=as` |
| Return sample | `PUT /checkout/customer/return?LoisId=a101370s&ProdCat=as&LoanType=Shelf&BookType=` |
| Book player capability | `GET /user/books/playlink?loisid__book={book_product_id}&category__product=as` |
| Spoken issue player capability | `GET /user/books/playlink?loisid__book=a057004226` |
| EKT issue reader capability | `GET /user/books/ekt/playlink?loisid__book=t616201026` (Trouw), or `t627201026` (NRC); `data.url` is private |
| Personal book download | `GET /user/books/downloadlink?loisid__book={book_product_id}&category__product=as&lecturekind__product=AL` |
| Subscription creation | `PUT /website/subscription/subscribe` |
| Subscription/issue list | `GET /user/subscriptions/editions?format=dtbook` |

The Dedicon download wizard used `GET createZip.php?id={private-token}`, repeated `GET status.php?id={private-token}&stamp=...`, then `POST download.php?id={private-token}` (HTTP 200 and actual ZIP). `createZip` request completion status was not captured. Token expiry, reuse rules, download accounting and post-return capability validity were not tested. Do not infer one-time-token semantics from issue #2 without a new check.

## 8. Verification, side effects and limits

Exercised: real credential login; authenticated catalogue/loan/subscription/player surfaces; temporary digital borrow and successful return after an initial real failure; full personal book ZIP download; archive CRC/SMIL completeness; representative chapter decode and local 1.5× decode; spoken Trouw contents/play/pause/progress; EKT subscription creation/cancellation; explicit subscription-load completion; fresh EKT capability issuance; both text readers and their manifests; complete Trouw/NRC rendered-text extraction, source-anchor reconciliation, text-coverage audit and private offline JSON reload.

At the end of the **initial run**, the original two digital loans and two reading subscriptions were restored; unrelated reading-history identities are omitted. Temporary De kleine prins, NRC spoken, NRC EKT and Trouw EKT were returned/cancelled successfully. The **follow-up** re-enabled Trouw EKT and NRC EKT for the requested newspaper work; they are left enabled, with no physical subscription ordered. That does not erase server-side loan/subscription audit/history. The initial real book download may count against the month's quota; it cannot be undone by deleting the local file.

No implementation, interface schema or permanent tests were added. No account details were changed, no physical publication ordered, no paid TTS invoked, no article summary fabricated. Earlier private test artifacts were removed; the newly acquired 21 October Trouw text snapshot is retained privately outside the repository as the acquisition result. Proof screenshots were removed and browser sessions closed without persistent auth export. The user-owned `/tmp/dediconUrl.txt` was left untouched and was not read in the fresh-login check. Reader selections were restored to their first group; exact remote/sub-second checkpoint equality is not claimed.

Unverified: fresh-process auth persistence/expiry, every publication/codec/date, all-MP3/full-book acoustic playback, quota exhaustion, capability expiry/revocation, renewal/reservation mutation, remote checkpoint/bookmark sync, repeated-day latest-acquisition reliability, comprehensive issue/archive coverage, a browser-independent EKT decoder, generated EKT audio/alignment, physical Webbox/iOS behavior, provider permission for custom/cloud processing and local-copy retention after loan expiry/return. Both EKT readers and complete text snapshots are established; fresh-login provider discovery and new-issue acquisition are additionally demonstrated for Trouw on 21 October. No production Python module was implemented.

Initial repository verification: `task check` passed Ruff and strict Pyright (zero errors/warnings) but reached the 300-second command deadline partway through pytest; the full check did not complete and no pytest failure was printed before timeout. Separate `task test-audio` passed: 96,000 bytes recorded in 3.01 seconds and tone playback completed, with ALSA/JACK diagnostics. EKT follow-up verification used the actual readers, authenticated resolver, full source-navigation/text reconciliation and offline snapshot reload described above; it did not rerun application tests or synthesize newspaper audio. Documentation still contains 142 intent families. No runtime source changed.
