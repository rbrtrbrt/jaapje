# B5 — Selectors Recon (runtime HTML parsing)

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `nrc-recon` (authenticated)

## Scope

The Provider Module uses `curl_cffi` (not a browser) at runtime, so "selectors" here means **HTML parsing targets** — CSS selectors / regex patterns used to extract data from server-rendered HTML responses. No Playwright/browser selectors are needed at runtime.

Most data is available via JSON APIs (see `api.md` B2), so selectors are needed only for:
1. Article body text (from article HTML)
2. TTS audio URL (from article HTML)
3. Article metadata (from JSON-LD in article HTML)

## Runtime selectors (verified across 3 articles)

### 1. Article body — `googlebot-article-content`

| Property | Value |
|---|---|
| Selector | `.googlebot-article-content p` |
| Contract basis | Named in JSON-LD `hasPart[0].cssSelector` — SEO-facing, semi-documented |
| Verified | 3/3 articles (19, 15, 11 paragraphs respectively) |
| Auth required | Yes — body truncated to 1 paragraph without session cookie |

**Parsing approach**: select all `<p>` descendants of the element with class `googlebot-article-content`. This excludes ads, "Lees ook" interstitials, and related-article blocks that live outside this container.

### 2. TTS audio URL — `dmt-audioplayer[src]`

| Property | Value |
|---|---|
| Selector | `dmt-audioplayer[src]` (custom element) |
| Attribute | `src` (full MP3 URL) |
| Bonus attr | `duration` (seconds, integer — available without downloading) |
| Contract basis | UI/DOM (visible-UI contract) — no JSON-LD field for audio |
| Verified | 11/12 articles (missing only for `illustratie` type — no body to narrate) |
| Auth required | No (the MP3 is public), but the article HTML must be fetched to find the URL |

**Parsing approach**: regex `<dmt-audioplayer[^>]*\ssrc="([^"]+\.mp3)"` from the article HTML. If absent, the article has no TTS audio (fall back to body text + Gemini TTS).

### 3. Article metadata — JSON-LD `*NewsArticle`

| Property | Value |
|---|---|
| Selector | `script[type="application/ld+json"]` |
| Contract basis | schema.org structured data — SEO-facing, highly stable |
| Verified | 3/3 articles have exactly 1 JSON-LD block |
| Auth required | Present in HTML regardless of auth (metadata is public; body is gated) |

**Critical**: the `@type` is **not always `NewsArticle`** — NRC uses schema.org subtypes:

| Article type (krant API) | JSON-LD `@type` |
|---|---|
| achtergrond | `BackgroundNewsArticle` |
| analyse | `AnalysisNewsArticle` |
| reportage | `ReportageNewsArticle` |
| interview | `NewsArticle` |
| column | `OpinionNewsArticle` |
| nieuwsbericht | `NewsArticle` |
| illustratie | `NewsArticle` |

**Parsing approach**: parse JSON-LD, match `@type` ending in `NewsArticle` (not exact `== "NewsArticle"`). Extract: `headline`, `description`, `datePublished`, `dateModified`, `author[]`, `articleSection`, `keywords[]`, `isAccessibleForFree`.

### 4. Headline — `h1`

| Property | Value |
|---|---|
| Selector | `h1` (first on page) |
| Verified | 3/3 articles |
| Note | Also available in JSON-LD `headline` — prefer JSON-LD as more stable |

### 5. Byline — `[class*="byline"]`

| Property | Value |
|---|---|
| Selector | element with class containing `byline` |
| Verified | 3/3 articles |
| Note | Visible byline DOM duplicates author names (rendering artefact). Prefer JSON-LD `author[]` array. |

## Selectors NOT needed at runtime

The following were considered in the plan but are **not needed** because a JSON API covers the function:

| Function | Covered by | Why no selector needed |
|---|---|---|
| Edition listing | `GET /de/data/NH/` (public JSON API) | Returns edition list with dates, titles, frontpage images |
| Edition sections + article list | `GET /de/data/NH/YYYY/MM/DD/` (public JSON API) | Returns full section taxonomy, page structure, article clippings |
| Login form | CAS POST to `login.nrc.nl` | Module POSTs credentials directly (curl_cffi), no browser form interaction |
| Paywall overlay dismiss | SSR resolves access | Module fetches with session cookie; paywall is pre-resolved server-side |
| Edition/date picker | Krant data API | Date is in the URL path, not a UI control |
| Section navigation | Krant data API or section index HTML | API returns structured section list |

## Verify gate

Each runtime selector has a snapshot/regex evidence + the control it operates:
- `.googlebot-article-content p` → article body text (verified 3/3)
- `dmt-audioplayer[src]` → TTS audio URL (verified 11/12)
- `script[type="application/ld+json"]` → article metadata (verified 3/3, subtypes catalogued)

## Confidence

**High.** All selectors verified across 3+ articles. Body and metadata selectors are SEO-facing (semi-documented), raising their contract stability. The TTS audio selector is a custom-element attribute — less stable than JSON-LD but consistent across all text-bearing articles.
