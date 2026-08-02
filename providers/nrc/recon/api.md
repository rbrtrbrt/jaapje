# B2 — Backend API Surface Recon

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `nrc-recon` (authenticated, `abonnee_digitaal_papier_deeltijd`)
**Replay method**: `curl` with exported session cookies (`nrcnl_session_id` + analytics cookies)

## Strategy ladder (contract-stability ranking)

Used to classify each endpoint. Ranked most → least stable:

1. **Public API** — no auth, documented/observed stable contract. Most stable.
2. **Cookie-authenticated API** — requires `nrcnl_session_id`, JSON response. Stable.
3. **UI/DOM (visible-UI contract)** — server-rendered HTML, selectors. Moderately stable (SEO-facing selectors more stable than ad-hoc).
4. **Internal intercept** — undocumented, discovered via network inspection. Least stable.

---

## Endpoint inventory

### 1. Krant edition data API — **PUBLIC API** (highest stability)

| Property | Value |
|---|---|
| URL patterns | `GET /de/data/NH/` (editions list)<br>`GET /de/data/NH/YYYY/MM/` (month grid)<br>`GET /de/data/NH/YYYY/MM/DD/` (edition detail) |
| Auth | **None required** — identical response with and without session cookie (verified: 296,322 bytes both ways) |
| Response | JSON |
| Contract level | **Public API** |

**Editions list** (`GET /de/data/NH/`) returns an array of recent editions:
```json
{
  "publication_date_date": "22 juni 2026",
  "publication_date_weekday": "maandag",
  "published_at": "2026-06-22T00:00:00Z",
  "href": "/krant/2026/06/22/",
  "package_id": 107406,
  "title": "maandag, 22 juni 2026",
  "frontpage": "https://images.nrc.nl/.../101-medium-12fee5.jpg"
}
```

**Edition detail** (`GET /de/data/NH/2026/06/22/`) returns the complete edition structure:
- `sections[]` — print katernen with `name`, `id`, `page`, `pages[]`, `document_ids[]`
- `pages[]` — physical pages with `book`, `boxes[]` (article clippings: `headline`, `label`, `url`, `document_id`, `bbox`, `clipping_pdf_url`)
- `paperheadlines[]` — lead stories with full article metadata (`article_id`, `article_type`, `headline`, `print_headline`, `href`, `article_published_at`, `label`, `slug`, `full_url`)
- `assets` — edition downloads (`epub`, `mobi`, `pdf_full`)
- `download` — signed S3 download URLs
- `id`, `publication`, `publication_date`, `title`, `created_at`

**This is the primary API for the Provider Module's edition/section/article-listing operations.** It is public, stable, and returns the full print-edition mental model in one call.

Replay evidence: `curl -s "https://www.nrc.nl/de/data/NH/2026/06/22/"` → 200, 296 KB JSON, 11 sections (Voorpagina through Cultuur), 23 pages, 35+ article boxes.

### 2. Search API — **Cookie-authenticated API**

| Property | Value |
|---|---|
| URL | `GET /nrseek/search/keyword?query=<q>` |
| Auth | Cookie (`nrcnl_session_id`) — returns results only when authenticated |
| Response | JSON |
| Contract level | **Cookie-authenticated API** |

Returns:
```json
{
  "facets": {},
  "from_": 0,
  "hits": [{"source": {"all_headlines": [...], ...}}],
  "size": <int>,
  "total": <int>
}
```

Each hit contains article metadata (headlines, URL, dates). `facets` supports filtering (empty in observed response; structure suggests section/date facets available).

Replay evidence: `curl -s -H "Cookie: ..." "https://www.nrc.nl/nrseek/search/keyword?query=drone"` → JSON with `total` count + `hits[]` array.

### 3. Login status — **Cookie-authenticated API**

| Property | Value |
|---|---|
| URL | `GET /login-status` |
| Auth | Cookie (`nrcnl_session_id`) |
| Response | JSON |
| Contract level | **Cookie-authenticated API** |

Authenticated response:
```json
{
  "accountCreated": "2010-09-07T21:43:37",
  "emailAddress": "<redacted>",
  "familyStatus": "main",
  "permissions": ["nrch-digitale-editie-zaterdag", "nrc-nl-premium", "nrc-online", ...]
}
```
Unauthenticated response: `{}` (empty object).

**Use**: session-validity check. The module calls this to verify the cached session cookie is still valid before fetching article bodies. If `{}`, re-authenticate.

### 4. Article body — **UI/DOM (visible-UI contract)**

| Property | Value |
|---|---|
| URL | `GET /nieuws/YYYY/MM/DD/<slug>-a<id>` |
| Auth | Cookie required for full body (paywall) |
| Response | Server-rendered HTML |
| Contract level | **UI/DOM (visible-UI contract)** — semi-documented via JSON-LD `hasPart[].cssSelector` |

**Without cookie**: article body truncated (1 paragraph — lead only). Paywall enforced.
**With cookie**: full body in `.googlebot-article-content` (18+ paragraphs, ~10 KB text).

Body selector `.googlebot-article-content` is named in the page's JSON-LD `<script type="application/ld+json">` (`hasPart[0].cssSelector`), making it a semi-documented, SEO-facing contract — more stable than an ad-hoc scrape.

Metadata also in JSON-LD (schema.org `NewsArticle`): `headline`, `description`, `datePublished`, `dateModified`, `author[]`, `articleSection`, `keywords[]`, `isAccessibleForFree`.

Replay evidence:
- Without cookie: 1 `<p>` tag total; `googlebot-article-content` region empty.
- With cookie: 18 `<p>` tags inside `.googlebot-article-content`, first paragraph starts "Terugvallen op een handboek kon Robert Brovdi niet…"

### 5. Section index — **UI/DOM (visible-UI contract)**

| Property | Value |
|---|---|
| URL | `GET /index/<section>/` (e.g. `/index/binnenland/`) |
| Auth | None required for listing (public) |
| Response | Server-rendered HTML |
| Contract level | **UI/DOM (visible-UI contract)** |

Returns article links as `/nieuws/YYYY/MM/DD/<slug>-a<id>` hrefs in the HTML. No JSON API for section listings — the krant edition API (#1) is the structured alternative.

Replay evidence: 51 article links found in `/index/binnenland/` HTML via `eval`.

### 6. Listing fragments — **Internal intercept** (least stable)

| Property | Value |
|---|---|
| URLs | `GET /data/fragments/latest-news`<br>`GET /data/fragments/most-read`<br>`GET /data/fragments/newsletter-banners` |
| Auth | None |
| Response | **HTML fragments** (not JSON) — `content-type: text/html` |
| Contract level | **Internal intercept** |

These are progressive-enhancement HTML snippets injected into the homepage, not structured content APIs. **Not suitable for the Provider Module** — they return HTML, not data, and their structure is tied to the homepage's rendering.

Replay evidence: `curl -s "https://www.nrc.nl/data/fragments/latest-news"` → `text/html`, starts with `<div class="timed-articles" …>`.

### 7. User data API (papi) — **Cookie-authenticated API** (out of scope for runtime)

| Property | Value |
|---|---|
| URL prefix | `GET /papi/api/v2/user/me/*` |
| Auth | Cookie |
| Response | JSON |
| Contract level | **Cookie-authenticated API** |

Endpoints observed: `/me/`, `/me/favorite/`, `/me/history/`, `/me/topic/`, `/me/settings`, `/me/stats/newest-issue-opened`, `/me/stats/issue-opened?pub_code=nh&pub_date=2026-06-22`.

**These are user-state APIs** (favorites, reading history, topic subscriptions, edition-open stats) — not content APIs. `papi/api/v2/article/a<ID>` returns `{"detail":"Not Found"}` (confirmed in B4). **Out of scope** for the Provider Module's read operations.

### 8. Paywall decision API — **Internal intercept** (out of scope for runtime)

| Property | Value |
|---|---|
| URL | `POST /paywall-api/api/zephr` |
| Auth | Cookie |
| Response | JSON (access decision) |
| Contract level | **Internal intercept** |

Called on every article load to determine paywall state. The module does **not** call this directly — the SSR HTML (#4) already contains the resolved result (full body when the session cookie grants access).

### 9. Edition downloads — **Public API** (S3-backed)

| Property | Value |
|---|---|
| URLs | `GET /de/data/s3/<token>/edition/epub/nrc_YYYYMMDD.epub`<br>`GET /de/data/s3/<token>/edition/mobi/nrc_YYYYMMDD.mobi`<br>`GET /de/data/s3/<token>/edition/NH-YYYY-MM-DD.pdf` |
| Auth | Signed URL (token in path) — no session cookie needed |
| Response | Binary file (epub/mobi/pdf) |
| Contract level | **Public API** (signed URL) |

The token is per-edition, returned in the edition detail API (#1) under `download`. URLs expire (token validity TBD). **Out of scope** for the text-provider binding (Jaapje reads aloud via TTS, not epub/pdf), but recorded for completeness.

---

## Summary: what the Provider Module uses

| Operation | Endpoint | Contract level | Auth |
|---|---|---|---|
| `list editions` | `GET /de/data/NH/` | Public API | None |
| `get edition` (sections + article list) | `GET /de/data/NH/YYYY/MM/DD/` | Public API | None |
| `get article` (full body) | `GET /nieuws/...` + parse `.googlebot-article-content` | UI/DOM (visible-UI) | Cookie |
| `search` | `GET /nrseek/search/keyword?query=` | Cookie-auth API | Cookie |
| Session validity check | `GET /login-status` | Cookie-auth API | Cookie |

**Key insight**: the edition/section structure (the print mental model) comes from a **public, no-auth JSON API** — the most stable contract level. Only the article body fetch requires the session cookie. This cleanly separates the "what's in the paper" (public) from "read the full article" (subscriber-gated) concerns.

## Confidence

**High.** All endpoints replayed via curl with/without cookies. Auth boundary verified for each. Contract levels assigned per the strategy ladder with evidence. The krant data API is a major finding — it replaces DOM scraping for edition/section structure with a structured JSON API.
