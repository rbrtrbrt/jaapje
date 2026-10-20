# NRC Binding Spec (technical control file)

> Historical specification of the removed binding. Current implementation: [provider README](../README.md) and [seven-tool contract](tool-calling-api.md). This document is retained as recon/design history, not the current implementation control file.

This is the single technical control file for the NRC Provider Module. It assembles the recon (B), the canonical CLI contract (D1), the Integrator scope decisions (D2), and the strategy note (D3) into one reference that the module (F) implements against and the skill (G) derives from.

The spec layer is the **controlled jargon boundary**: print vocabulary on the argument side (the mental model), web vocabulary on the source side (the implementation). Web jargon appears freely here, by design — it does not appear in `mental-model/`.

---

## E1 — Login & credential plumbing

**Auth mechanism**: CAS (Central Authentication Service) SSO at `login.nrc.nl`, exchanged for a persistent session cookie on `www.nrc.nl`. Full login flow traced in `recon/login.md` §"Login flow".

**Session cookie**: `nrcnl_session_id`
- Domain: `www.nrc.nl`
- HttpOnly: true
- Expiry: ~31 days
- Carries subscriber identity; no CAS ticket cookie remains after the exchange.

**Credential env vars** (read at runtime via `os.environ`; never baked into the binding):

| Env var | Purpose |
|---|---|
| `NRC_USERNAME` | Account email (CAS form field `email`) |
| `NRC_PASSWORD` | Account password (CAS form field `password`) |

**Module auth strategy**: cache the `nrcnl_session_id` cookie; replay it until a paywall-deny (truncated Body on a subscriber article — detection signal `BODY_TRUNCATED_ON_PREMIUM_ARTICLE`, pitfall P1) or a `login-status` response of `{}`. On either signal, re-authenticate via the CAS POST and cache the new cookie. The single-use CAS service ticket is never cached or replayed.

**Session-validity check**: before any operation that requires the subscriber session (O4 `get`, O6 `search`), the module calls `GET /login-status` (cookie-authenticated API, rung 2 — `recon/api.md` §3). An authenticated response carries the account's `permissions[]` array; an unauthenticated response is `{}`. This is cheaper than attempting a Body fetch and parsing for truncation.

**Subscription tier**: the recon-verified account is `abonnee_digitaal_papier_deeltijd` (part-time digital+print). The `subscription_type` field (visible in Parsely analytics pings) and the `permissions[]` array from `login-status` are the authoritative access determinants. Access scope for other tiers is not verified — see `recon/rating.md` gap 3.

**Recon reference**: `recon/login.md` (full flow, cookie properties, alternate login methods, anti-bot posture).

### Verify gate
No credential values present in this file. The two env vars (`NRC_USERNAME`, `NRC_PASSWORD`) are named by purpose; no defaults, no sample values. ✓

---

## E2 — API inventory + transport ladder rung

**Chosen transport rung**: plain HTTP via `curl_cffi` (browser-impersonation TLS profile). No headless browser, no Playwright at runtime.

**Reason** (referencing B2 replay results): NRC does not resist automation — no CAPTCHA, no Cloudflare managed challenge, no JS proof-of-work (`recon/login.md` §"Anti-bot / challenge posture", `recon/rating.md` §"Resists automation"). Article bodies are server-rendered in the initial HTML response — no XHR/hydration replay needed (`recon/content-delivery.md` §"Content delivery mechanism"). The CAS login is a plain form POST. All operations (O1–O6) are satisfiable with HTTP requests + HTML parsing.

`curl_cffi` is chosen over plain `requests` for its browser-impersonation TLS fingerprint, which avoids the trivial bot-detection signal that `requests`'s default TLS profile presents. This is a courtesy/robustness measure, not a requirement — NRC did not challenge `curl` during recon.

**API inventory** (the operations' sources; full detail in `recon/api.md` and `spec/strategy-note.md`):

| Operation | Source | Contract level | Auth |
|---|---|---|---|
| O1 `list editions` | `GET /de/data/NH/` | Public API (rung 1) | None |
| O2 `list sections` / `get edition` | `GET /de/data/NH/YYYY/MM/DD/` | Public API (rung 1) | None |
| O3 `list articles` | Derived from O2 response | Public API (rung 1) | None |
| O4 `get` (Body) | `GET /nieuws/...` + `.googlebot-article-content p` | UI/DOM visible-UI (rung 3, SEO-facing) | Cookie |
| O5 `play` — URL discovery | `GET /nieuws/...` + `dmt-audioplayer[src]` | UI/DOM visible-UI (rung 3, product-feature) | Cookie (to fetch HTML) |
| O5 `play` — MP3 download | `GET static.nrc.nl/tts/...` | Public API (rung 1) | None |
| O6 `search` | `GET /nrseek/search/keyword?query=` | Cookie-authenticated API (rung 2) | Cookie |
| Session check | `GET /login-status` | Cookie-authenticated API (rung 2) | Cookie |

No rung-4 (internal intercept) source is used. The Zephr paywall API (`POST /paywall-api/api/zephr`) is explicitly *not* called — the SSR HTML resolves access (D3 forbidding rule).

**Recon reference**: `recon/api.md` (9 endpoint groups classified), `spec/strategy-note.md` (per-operation justification + rejected sources).

### Verify gate
Rung chosen (plain HTTP / `curl_cffi`) with a reason referencing B2 replay results (no anti-bot, SSR bodies, plain CAS POST). ✓

---

## E3 — Client-side routing map + selectors

The module uses `curl_cffi` (not a browser) at runtime, so "selectors" here means **HTML parsing targets** — CSS selectors and regex patterns applied to server-rendered HTML responses. No Playwright/browser selectors are needed at runtime.

### Runtime selectors (each referenced from `recon/selectors.md`)

| # | Selector | Purpose | Contract basis | Used by |
|---|---|---|---|---|
| 1 | `.googlebot-article-content p` | Article Body text (ordered paragraphs) | Named in JSON-LD `hasPart[0].cssSelector` — SEO-facing, semi-documented | O4 `get` |
| 2 | `dmt-audioplayer[src]` (+ `duration` attr) | Luister-versie MP3 URL + duration | UI/DOM visible-UI (product-feature custom element); no JSON-LD field | O5 `play` (URL discovery stage) |
| 3 | `script[type="application/ld+json"]` (match `@type` ending in `NewsArticle`) | Article metadata: headline, lead, byline, section, kicker, timestamps, paywall flag | schema.org structured data — SEO-facing, highly stable | O4 `get` (metadata), O5 `play` (metadata) |

**Critical parsing note** (pitfall P3): the JSON-LD `@type` is **not always `NewsArticle`** — NRC uses schema.org subtypes (`BackgroundNewsArticle`, `AnalysisNewsArticle`, `ReportageNewsArticle`, `OpinionNewsArticle`, …). The parser must match `@type` *ending in* `NewsArticle`, not exact `== "NewsArticle"`. An exact match silently drops most articles. The forbid-list test (F6) asserts the suffix match.

### Selectors NOT needed at runtime (each marked with the API that covers it)

| Function | Covered by | Why no selector needed |
|---|---|---|
| Edition listing | `GET /de/data/NH/` (public JSON API) | Returns edition list with dates, titles, frontpage images |
| Edition sections + article list | `GET /de/data/NH/YYYY/MM/DD/` (public JSON API) | Returns full section taxonomy, page structure, article clippings |
| Login form | CAS POST to `login.nrc.nl` | Module POSTs credentials directly (`curl_cffi`), no browser form interaction |
| Paywall overlay dismiss | SSR resolves access | Module fetches with session cookie; paywall is pre-resolved server-side |
| Edition/date picker | Krant data API | Date is in the URL path, not a UI control |
| Section navigation | Krant data API | API returns structured section list |
| Headline (`h1`) | JSON-LD `headline` | Prefer JSON-LD (more stable) — `h1` is a fallback only |
| Byline (`[class*="byline"]`) | JSON-LD `author[]` array | Prefer JSON-LD (structured, no rendering artefact) — visible byline DOM duplicates names |

### Cache path for progressive-download playback (O5)

| Item | Value |
|---|---|
| SSD cache directory | `/home/jaapje/cache/nrc/` |
| Filename pattern | `<article_id>.mp3` (e.g. `a4930367.mp3`) |
| Deterministic | Yes — keyed off the stable Article identifier |
| Cache check | `play` checks the path first; complete file → play from disk; partial → resume download; absent → download with progressive playback |

**Recon reference**: `recon/selectors.md` (all selectors verified across 3+ articles; subtypes catalogued; selectors-not-needed table).

### Verify gate
Every selector in B5 (`recon/selectors.md`) is referenced here or marked "not needed at runtime" with the covering API. The three runtime selectors (body, audio URL, JSON-LD) + the two JSON-LD-preferred fallbacks (headline, byline) + the six not-needed functions are all accounted for. ✓

---

## E4 — Rate limits enforced + ToS Integrator decision

### Rate limit

**Enforced limit**: 1 request per 2 seconds (self-imposed courtesy), enforced client-side before each HTTP request. Exceeding it raises `RateLimitError` (`nrc.rate_limit`) — the module never lets the server see a burst.

**Basis**: NRC publishes no numeric rate limit (no `X-RateLimit-*` headers, no documented limit — `recon/tos.md` §"Rate limits"). The Leveringsvoorwaarden Article 7.5 prohibits "overbelasting" (overloading) in general terms. The 1-req/2s limit is conservative — recon fired ~27 requests in quick succession with no throttle, so the real threshold (if any) is higher. The module does not probe for the ban threshold (the "don't get banned by discovery" rule).

**Scope**: the limit applies to all HTTP requests the module makes (API calls, article fetches, MP3 downloads, session checks). The MP3 download (O5 stage 2) is a large file transfer — it is counted as one request for rate-limit purposes (the transfer itself is not throttled mid-stream, only the initiation).

### ToS Integrator decision (per-clause)

> **Spike rule #5**: ToS is not honoured by default. The Integrator decides per clause whether to honour or ignore it, with a recorded reason. The decisions below were recorded in an interview with the Integrator.

### Substantive legal clauses

| Clause | Posture | Integrator's decision | Reason |
|---|---|---|---|
| **CDSM Article 4 reservation** (robots.txt preamble) — explicit rights reservation against text/data mining, extraction, scraping, automatic data collection | Prohibits automated extraction | **Ignore.** | Jaapje serves a single blind End User who is a paying subscriber. The extraction is for accessibility (TTS playback / pre-recorded audio), not data mining or ML training. The CDSM reservation targets commercial mining, not personal-accessibility use of a subscription. |
| **Leveringsvoorwaarden Art. 1.10/1.11** — subscription rights are personal; no sharing with third parties; household exception for personal non-commercial use | Prohibits sharing with third parties | **Ignore the third-party prohibition, relying on the household exception.** | Jaapje is a single device in the subscriber's household, used by the subscriber for personal accessibility. This is plausibly within "huiselijke kring ... persoonlijke en niet commerciële doeleinden." The exception covers Jaapje's use. |
| **Leveringsvoorwaarden Art. 7.5** — subscriber must refrain from overloading the service/networks or negatively affecting other users | Prohibits overloading | **Honour via the self-imposed 1-req/2s rate limit.** | The clause prohibits "overbelasting"; the conservative limit (E4 §Rate limit) demonstrably avoids overloading. No further action needed. |
| **Leveringsvoorwaarden Art. 1.9** (business) — IP/confidentiality clauses survive subscription termination; cached content may remain covered | IP survives termination | **Ignore entirely.** | Jaapje is a single-user household accessibility device; the IP/confidentiality survival clause is a B2B concern that does not apply to a household device. (Note: a stricter posture would purge cached MP3s on unsubscribe — not adopted.) |

### robots.txt path rules

| Path / rule | Disallowed? | Integrator's decision | Reason |
|---|---|---|---|
| **`/data/`** (listing fragments) | Yes | **Ignore.** | robots.txt is crawl guidance for crawlers, not a binding contract for an authenticated subscriber session. The module does not use these fragments regardless (out of scope), but the Integrator's basis is the subscriber-session framing, not the non-use. |
| **`/de/data/s3/`** (edition downloads: epub/mobi/pdf) | Yes | **Ignore.** | Same basis as `/data/`. The module does not download editions regardless (out of scope — Jaapje reads aloud, does not render editions). |
| **`/de/data/NH/`** (krant data API — the binding's primary source for O1/O2/O3) | **No** (not in disallow list; under `/de/data/`, not `/data/`) | **Ignore.** | The path is not disallowed. The CDSM preamble's general reservation is covered by the CDSM decision above (ignore, for accessibility use). The krant API is the binding's most stable source (rung 1); honouring the preamble as covering it would mean not binding. |
| **`/search/`** (search HTML page) | Yes | **Ignore.** | robots.txt is crawl guidance. The module does not use the search HTML page — it uses the JSON API `/nrseek/search/keyword`, which is not in the disallow list. The Integrator's basis is the subscriber-session framing. |
| **AI bot blocklist** (~80 AI crawler user-agents) | Yes (identity-based) | **Ignore.** | The blocklist targets AI training crawlers. Jaapje uses a subscriber session with a browser-like user-agent, not an AI crawler user-agent. Not applicable to this binding. |

### Summary of posture

The Integrator's overall posture: **Jaapje is an authenticated subscriber client operating in the subscriber's household for personal accessibility, not a crawler or a third-party data miner.** robots.txt and the CDSM reservation target crawlers and miners; the Leveringsvoorwaarden's household exception covers Jaapje's use; the only clause honoured operationally is the no-overloading clause (via the self-imposed rate limit). All other clauses are ignored on the subscriber-session/household basis.

This posture is recorded for transparency. It is the Integrator's judgement, not the recon's — the recon captured the clauses; the Integrator decided per clause. A future Integrator (or legal review) may revisit any decision; the per-clause table makes each decision auditable.

**Recon reference**: `recon/tos.md` (robots.txt preamble + Disallow rules + AI blocklist, Leveringsvoorwaarden Art. 1.9/1.10/1.11/7.5, rate-limit posture, watermarking/DRM absence).

---

## E5 — Two-layer overlay scheme

The binding has two layers: a **seed** (this file + the mental model + the module, shipped and version-controlled) and a **device-local overlay** (runtime observations: drift notes, health flags, cached selector overrides). The overlay never edits the seed at runtime; it wins by stable id when the two disagree.

### Seed (this binding, version-controlled)

The seed is everything under `providers/nrc/` committed to the repo: `FRAMING.md`, `RULES.md`, `recon/`, `mental-model/`, `spec/`, `module/`, `skill/`, `tests/`. The seed defines the *expected* contract — what the module assumes about NRC's feeds and selectors.

### Device-local overlay (runtime, per-device)

The overlay lives on the device (e.g. `/home/jaapje/overlay/nrc/`) and captures *observed* deviations from the seed:

| Overlay entry | Purpose | Written by |
|---|---|---|
| `health.json` | Health state (`healthy` / `suspect` / `broken`) + the drift signal that triggered it | The module, on any `DriftError` or repeated `ServerError` |
| `drift-notes.jsonl` | Append-only log of drift events (timestamp, operation, signal, observed vs. expected) | The module, on each drift detection |
| `selector-overrides.json` | Cached alternative selectors discovered at runtime (e.g. a renamed body container) | The module or an Administrator, on manual recovery |

### Resolution rule: local overlay wins by stable id

When the module fetches, it consults the overlay first:
- If `health.json` says `broken` for a core operation, the module refuses to call it and reports the breakage (no silent failure).
- If `health.json` says `suspect` for an operation, the module follows the documented fallback path (e.g. O5 falls back to O4 when the audio selector is suspect — pitfall P2).
- If `selector-overrides.json` has an entry for a selector, the override is used instead of the seed's selector. The seed is *not* edited — the override shadows it locally.

### Promotion path: overlay → seed

The overlay is **never promoted automatically**. Promotion is a re-recon event:

1. An Administrator (or the spike's drift canary, H2/H3) notices a persistent overlay entry (a drift note that recurs across sessions, or a `suspect` health state that doesn't clear).
2. A re-recon is conducted: the recon agent re-runs the relevant B steps against live NRC, confirms the contract change, and updates the seed (`recon/`, `mental-model/`, `spec/`, `module/`).
3. The overlay entry is cleared once the seed reflects the new contract.
4. The change is committed and version-controlled — the seed's commit history is the audit trail of contract evolution.

This ensures that contract changes are *deliberate* (a human or the spike process approves them) rather than *accumulated* (the overlay silently drifting away from the seed over time).

### Re-recon triggers

| Trigger | Action |
|---|---|
| `DriftError` on a core operation (O1/O2/O4) | Health → `broken`; module refuses the operation; Administrator notified via Tailscale |
| `DriftError` on O5's audio selector | Health → `suspect` for O5; module falls back to O4; drift note logged |
| Drift canary (H2) fails a pattern assertion | Health → `suspect` for the affected operation; drift note logged |
| Overlay entry persists >7 days | Flag for re-recon; Administrator reviews |

**Recon reference**: `RULES.md` §"Drift Detection" (drift signals, health states, write-back).

### Verify gate
Section states the promotion/re-recon path from overlay → seed: overlay never auto-promotes; re-recon is a deliberate event that updates the seed; the overlay is cleared once the seed reflects the new contract. ✓
