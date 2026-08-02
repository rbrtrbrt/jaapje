# C3 — Operations with Conditions & Error Scenarios

Each operation is named in print vocabulary and targets the aggregates from `aggregates.md`. Error scenarios map to the typed exceptions defined in `RULES.md` §"Exception Hierarchy". The transport mechanics (which feed, which selector, which cookie) appear only as evidence pointers — the operation itself speaks only of Editions, Sections, and Articles.

---

## O1 — List Editions

Return the set of available Editions for a Title, most recent first.

| Aspect | Value |
|---|---|
| **Inputs** | Title (default `NRC`); optional count limit. |
| **Returns** | A list of Edition identities (`(Title, edition date)`) with each Edition's display title and front-of-paper image reference. |
| **Preconditions** | None on auth — the Edition listing feed is public. |
| **Evidence** | `recon/api.md` §1 (`GET /de/data/NH/`, public JSON, no cookie). |

**Error scenarios**

- *Transport failure (no provider response)* → `NetworkError` (`nrc.network`). Recovery: retry with backoff.
- *Provider returns 5xx* → `ServerError` (`nrc.server`). Recovery: retry after backoff; on repeat failure, health → `suspect`.
- *Response is not JSON or lacks the expected edition array* → `DriftError` (`nrc.drift`). The Edition-listing contract broke; health → `suspect`, follow the C5 fallback (surface "no editions available" rather than a silent empty list).

---

## O2 — Get an Edition (its Sections and Articles)

Given an Edition identity, return its ordered Sections, and for each Section the Articles it contains (headline, Article identifier, byline, kicker, publication timestamp).

| Aspect | Value |
|---|---|
| **Inputs** | Edition identity `(Title, edition date)`. |
| **Returns** | The Edition's Section list with each Section's Articles (metadata only — bodies are fetched separately via O4). |
| **Preconditions** | The edition date is a real calendar date in a parseable form. |
| **Evidence** | `recon/api.md` §1 (`GET /de/data/NH/YYYY/MM/DD/`, public JSON: `sections[]`, `pages[]`, `paperheadlines[]`). |

**Error scenarios**

- *No Edition was published on the requested date* → `NotFoundError` (`nrc.not_found`). Distinguished from `EmptyResultError`: the Edition itself does not exist, not "exists but bare."
- *Malformed date (not a real calendar date, or a date before 1970)* → `ArgumentError` (`nrc.argument`). Raised before any fetch.
- *Edition exists but returns zero Sections* → `DriftError` (`nrc.drift`). A published Edition always has at least the Voorpagina (invariant E2); zero Sections means the contract broke.
- *Transport / 5xx* → `NetworkError` / `ServerError` as in O1.

---

## O3 — List Articles in a Section

Given an Edition and a Section name, return the ordered Articles in that Section.

| Aspect | Value |
|---|---|
| **Inputs** | Edition identity; Section (katern) name. |
| **Returns** | Ordered Article metadata list for that katern. |
| **Preconditions** | The Edition exists (else `NotFoundError`). The Section name is from the print katernen vocabulary (else `ArgumentError`). |
| **Evidence** | Derived from O2's Edition data — the same public feed carries Section→Article membership. No separate fetch. |

**Error scenarios**

- *Section name not in the print katernen* (e.g. caller asks for `Den Haag`) → `ArgumentError` (`nrc.argument`). The mental model does not recognise website-only sections.
- *Section exists in the Edition but holds no Articles today* → `EmptyResultError` (`nrc.empty_result`). A bare Section is a legitimate empty answer, not a failure (invariant S2).
- *Edition does not exist* → `NotFoundError` (propagated from O2).
- *Section listed in the Edition but the Article list is missing* → `DriftError` (`nrc.drift`).

---

## O4 — Get an Article (Body)

Given an Article identifier, return its full Body text plus metadata (headline, lead, byline, kicker, section, timestamps).

| Aspect | Value |
|---|---|
| **Inputs** | Article identifier (`a<digits>`). |
| **Returns** | Headline, Lead, Body (ordered paragraphs), Byline, Kicker, Section, timestamps. |
| **Preconditions** | A valid subscriber session is held (the Body is subscriber-gated). |
| **Evidence** | `recon/content-delivery.md` §"Full body available authenticated" — Body in the server-rendered HTML within the named content container; metadata in JSON-LD. `recon/selectors.md` §1, §3. |

**Error scenarios**

- *No valid subscriber session (cookie absent/expired, or paywall denies the Body)* → `AuthError` (`nrc.auth`). Recovery: re-authenticate, then retry once. The Body container present but empty/lead-only on an Article JSON-LD marks as subscriber-only is the detection signal.
- *Article identifier not found in the archive* → `NotFoundError` (`nrc.not_found`). The Article address resolves to no Article.
- *Article resolved but the Body container is absent on a text-bearing Article* (krant `article_type ≠ illustratie`) → `DriftError` (`nrc.drift`). Health → `suspect`; the module falls back to the Luister-versie (O5) or, failing that, reports the Article as unreadable rather than returning a silent empty Body (invariant A3).
- *Self-imposed courtesy limit hit* → `RateLimitError` (`nrc.rate_limit`). Raised client-side before the request is sent (see `RULES.md` §Transport Selection).
- *Transport / 5xx* → `NetworkError` / `ServerError`.

---

## O5 — Get an Article's Luister-versie (spoken edition)

Given an Article identifier, return the pre-recorded spoken rendering — its audio address and duration — when one exists.

| Aspect | Value |
|---|---|
| **Inputs** | Article identifier (`a<digits>`). |
| **Returns** | The Luister-versie value object: `(audio address, duration in seconds)`. |
| **Preconditions** | None on auth — the spoken audio itself is public. The Article's HTML must be fetched to discover the audio address (it is not derivable from metadata). |
| **Evidence** | `recon/content-delivery.md` §"Pre-recorded TTS audio" (public MP3, seekable); `recon/selectors.md` §2 (the audio player element carries `src` and `duration`). |

**Error scenarios**

- *Article has no Luister-versie* (illustration/cartoon, or ~8% of text-bearing Articles) → `EmptyResultError` (`nrc.empty_result`). This is the documented fallback trigger: the caller should fall back to O4 (Body) + Gemini TTS. Not a failure.
- *Article identifier not found* → `NotFoundError`.
- *The audio player element is absent on an Article the krant data marks as having audio* → `DriftError` (`nrc.drift`). The selector contract broke; health → `suspect`; fall back to O4.
- *Transport / 5xx* → `NetworkError` / `ServerError`.

---

## O6 — Search Articles

Find Articles by keyword across the Title's archive.

| Aspect | Value |
|---|---|
| **Inputs** | A free-text query; optional date range or Section facet. |
| **Returns** | A list of Article matches (identifier, headline, byline, publication date, section). |
| **Preconditions** | A valid subscriber session (the search feed is subscriber-gated). |
| **Evidence** | `recon/api.md` §2 (`GET /nrseek/search/keyword?query=`, cookie-authenticated JSON: `hits[]`). |

**Error scenarios**

- *No valid session* → `AuthError` (`nrc.auth`). Recovery: re-authenticate, retry once.
- *Query yields zero matches* → `EmptyResultError` (`nrc.empty_result`). A legitimate empty answer.
- *Empty or whitespace-only query* → `ArgumentError` (`nrc.argument`). Raised before any fetch.
- *Response is not JSON or lacks the `hits` array* → `DriftError` (`nrc.drift`).
- *Transport / 5xx / rate limit* → `NetworkError` / `ServerError` / `RateLimitError`.

> **Scope note (open for D2)**: whether `search` ships in v1 is decided by the Integrator scope dialog. The operation is modelled here so the mental model is complete; D2 may defer it.

---

## Operation→error map (summary)

| Operation | AuthError | ArgumentError | NotFoundError | EmptyResultError | RateLimitError | NetworkError | ServerError | DriftError |
|---|---|---|---|---|---|---|---|---|
| O1 List Editions | — | — | — | — | ✓ | ✓ | ✓ | ✓ |
| O2 Get Edition | — | ✓ | ✓ | — | ✓ | ✓ | ✓ | ✓ |
| O3 List Articles in Section | — | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| O4 Get Article Body | ✓ | — | ✓ | — | ✓ | ✓ | ✓ | ✓ |
| O5 Get Luister-versie | — | — | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| O6 Search | ✓ | ✓ | — | ✓ | ✓ | ✓ | ✓ | ✓ |

Every operation has at least one error scenario mapped to a typed error from `RULES.md`. ✓ = possible; — = not applicable.
