# B4 — Content Delivery Recon (text only)

> Historical June evidence. The [authenticated October re-recon](edition-reading-2026-10.md#authenticated-completion-using-the-main-checkout-credentials) supersedes claims below that paragraph extraction is immediately speech-ready or that NRC audio is professionally human-narrated: it found caption/promotion contamination, missing headings/lists and inline-spacing loss. Downloadable MP3 delivery was rechecked, and [actual Gemini 3.8 synthesis](gemini-tts-2026-10.md) now has measured results.

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `nrc-recon` (authenticated, `abonnee_digitaal_papier_deeltijd`)

## Full body available authenticated: **YES**

Source location: **server-rendered HTML**, body selector `.googlebot-article-content` (named in JSON-LD `hasPart[].cssSelector`). The article `<p>` tags are present in the initial server HTML — no XHR/fetch is needed to load the body.

Evidence (article `a4930367`, authenticated):
- 20 body paragraphs in the DOM immediately after `networkidle` (no client-side fetch for body).
- Total body text length: 10,160 characters.
- A second article (`a4919912`, B1) returned 35 paragraphs authenticated.

## Content delivery mechanism

**Server-rendered HTML** — the article body is embedded in the page's initial HTML response. NRC does **not** deliver article content via a JSON content API for the website path.

- The `papi/api/v2/article/a<ID>` endpoint was probed and returned `{"detail":"Not Found"}` — `papi` is a **user-data** API (favorites, history, topics, settings, issue stats), not a content API.
- Listing fragments exist as HTML fragment endpoints: `GET /data/fragments/latest-news`, `/data/fragments/most-read`, `/data/fragments/newsletter-banners`. These return HTML snippets, not JSON article objects.

**Strategy-ladder note (for D3)**: the article body comes from the **visible-UI contract** (server-rendered DOM), contract level = "UI/DOM (visible-UI contract)". This is stable for NRC because the body selector is named in JSON-LD (`hasPart[].cssSelector`) — a semi-documented, SEO-facing contract, not an ad-hoc scrape.

## Article metadata: JSON-LD (structured)

Every article page embeds a `<script type="application/ld+json">` block with a schema.org `NewsArticle` object. This is the **primary structured-metadata source** — cleaner and more stable than scraping the visible byline DOM.

Full fields observed (article `a4930367`):

| Field | Value (example) | Notes |
|---|---|---|
| `@type` | `NewsArticle` | schema.org |
| `headline` | full headline string | |
| `description` | lead/standfirst | TTS-intro candidate |
| `dateCreated` | `2026-06-21T09:32:27+00:00` | ISO 8601, UTC |
| `datePublished` | `2026-06-21T09:32:27+00:00` | |
| `dateModified` | `2026-06-22T07:33:03+00:00` | corrections/updates tracked |
| `url` | canonical article URL | |
| `author[]` | `[{Person: name, url}]` | see B3 |
| `articleSection` | `"buitenland"` | authoritative section tag |
| `keywords[]` | `["technologie","oorlog","oekraïne",…]` | topic tags |
| `isAccessibleForFree` | `false` | **paywall flag** |
| `isPartOf.productID` | `"nrc.nl:basic"` | product/tier |
| `hasPart[].cssSelector` | `.googlebot-article-content` | **body selector** |
| `image` / `thumbnailUrl` | `images.nrc.nl/…` | not needed for TTS |

## Paywall truncation behaviour

- **Paywall decision provider**: Zephr. `POST https://www.nrc.nl/paywall-api/api/zephr` is called on every article load; the response gates body visibility.
- **`isAccessibleForFree` in JSON-LD** marks premium content (`false` = subscriber-only). This is a static per-article flag; the dynamic access decision is Zephr's (per session).
- **Logged-out**: body is truncated; a paywall overlay/modal (`dmt-login-modal` / paywall container) is shown. (Observed in B1: the article DOM has a `[class*="paywall"]` element present even when authenticated — it is unlocked, not absent.)
- **Authenticated (subscriber)**: full body rendered server-side; paywall container present but dismissed.

**For the Provider Module**: fetch the article HTML with the `nrcnl_session_id` cookie; parse `.googlebot-article-content` paragraphs for the body; read JSON-LD for metadata. No need to call the Zephr endpoint directly — the SSR HTML already contains the full body when the session cookie grants access.

## Body-to-speech suitability

The body is plain text in `<p>` tags within `.googlebot-article-content`. Inspection of article `a4930367` found:

- **No paywall truncation** when authenticated (full 20 paragraphs).
- **Embedded media**: images present (ignored for TTS); no video/audio in the body of this article. Alt text available but not required.
- **Ad injection**: none inside `.googlebot-article-content` (ads are in separate slots/iframes).
- **"Lees ook" / related interstitials**: present elsewhere on the page but **outside** `.googlebot-article-content` — scoping the extraction to this selector avoids them.
- **Pagination**: none observed — articles are single-page.
- **Result**: the extracted `<p>` text is directly suitable as Gemini TTS input. No additional cleaning beyond selector-scoping needed.

## Confidence

**High.** Body delivery mechanism (SSR HTML + JSON-LD metadata) confirmed across 2 articles. Paywall boundary confirmed by authenticated-vs-logged-out comparison (B1 + B4). Body selector is documented in JSON-LD, raising its contract stability.

## Evidence artifacts

- B1 `evidence-home-logged-in.png` (authenticated state)
- Network log: `papi` endpoints (user-data only), `data/fragments/*` (HTML fragments), `paywall-api/api/zephr` (paywall decision)
- JSON-LD excerpt captured inline above

---

## Pre-recorded TTS audio (major finding)

NRC pre-generates a spoken-word MP3 for most articles, exposed via the "Luister" (`<dmt-audioplayer>`) button. **This audio is publicly downloadable — no session cookie required** — and could let Jaapje skip Gemini TTS for NRC articles entirely, using NRC's own professional narration.

### Audio delivery

| Property | Value |
|---|---|
| URL pattern | `https://static.nrc.nl/tts/<article_id>-<YYYYMMDD>-<HHMMSS>.mp3` |
| Auth | **None** — public, no cookie needed (verified: 200 with and without cookie) |
| Format | MPEG ADTS, layer III, 96 kbps, 44.1 kHz, Monaural |
| Duration | article-length (e.g. 688s / ~11.5 min for a 6-min-read article; 676s for another) |
| File size | ~8 MB per article (8,262,784 bytes / 8,120,469 bytes observed) |
| HTTP Range | **Supported** (206 Partial Content, `content-range: bytes 0-1023/8262784`) — seekable |
| CDN | Cloudflare, cached (`cf-cache-status: HIT`, `cache-control: max-age=172800` = 48h) |
| Origin | S3 (`x-amz-server-side-encryption: AES256`) |
| Encoder | Lavf58.45.100 (FFmpeg/libav) |

### URL is NOT derivable — must be scraped from SSR HTML

The timestamp in the filename (`4930367-20260622-073333.mp3`) does **not** match any JSON-LD date field:
- `dateModified` = `2026-06-22T07:33:03` → would be `073303`, but file is `073333`
- The timestamp appears to be the TTS generation time (when NRC rendered the audio), not a published metadata field.

The TTS URL is embedded in the **SSR article HTML** inside a `<dmt-audioplayer>` element:
```html
<dmt-audioplayer class="vorm__article-audioplayer" data-is-tts-player=""
  description="..." duration="676"
  src="https://static.nrc.nl/tts/4930367-20260622-073333.mp3">
</dmt-audioplayer>
```

**Extraction**: parse the article HTML for `dmt-audioplayer[src]` — the `src` attribute holds the full MP3 URL. The `duration` attribute (seconds) is also available without downloading the file.

**No JSON-LD field**: the `NewsArticle` JSON-LD has no `audio`/`tts`/`spoken` field. The URL exists only in the DOM.

### Coverage: 11 of 12 articles (92%)

Survey of 12 articles from today's edition (`/de/data/NH/2026/06/22/`):

| Article type | TTS present? |
|---|---|
| achtergrond (background) | Yes |
| analyse | Yes |
| reportage | Yes |
| interview | Yes |
| nieuwsbericht (news) | Yes |
| column | Yes |
| commentaar | Yes |
| recensie (review) | Yes |
| **illustratie** (cartoon/illustration) | **No** — no text body to narrate |

Articles without TTS are those with no readable body text (illustrations, cartoons). The TTS player is present in the DOM for all article types, but the `src` is empty/absent for non-text content.

### Auth boundary

The TTS MP3s are **public** — no paywall, no cookie. This is notable: the article *body text* is subscriber-gated (B4 above), but the *spoken audio* is not. NRC appears to expose TTS audio publicly (likely for SEO/podcast discovery), while gating the written text.

**Implication for the Provider Module**: even an unauthenticated session can retrieve article audio. However, the TTS URL must be scraped from the article HTML, and the article HTML body is paywalled — so the module still needs the session cookie to reliably reach the `<dmt-audioplayer>` element (it's in the header region, but the page may redirect unauthenticated users to a paywall before rendering).

### Implications for Jaapje

This finding has significant implications for the Provider Module's content strategy:

1. **Audio-first delivery**: `get article` could return a **playable MP3 URL** instead of (or alongside) body text. This eliminates Gemini TTS latency and quality loss for NRC articles.
2. **Streaming vs. download**: the MP3s support HTTP Range (seekable) — the module could stream directly to `AudioHAL` for immediate playback, or download to SSD for offline/seek. Both are viable.
3. **Canonical CLI contract impact**: this may justify a `stream` or `play` verb for NRC (audio URL → AudioHAL), separate from `get` (text body → Gemini TTS). This was an open question in spike #30 — NRC is now a **hybrid text/audio provider**, not a pure text provider.
4. **Fallback chain**: for articles without TTS (illustrations), fall back to body-text + Gemini TTS. The module should expose both paths.

### Confidence

**High.** Audio URL, format, auth status, Range support, and CDN caching all verified via curl replay. Coverage surveyed across 12 articles (92% have TTS). One caveat: the TTS generation timestamp is opaque (not derivable), so the module must scrape the `dmt-audioplayer[src]` from article HTML — this is a UI/DOM contract, less stable than an API field.

### Evidence artifacts

- Downloaded test files: `/tmp/nrc-tts-test-nocookie.mp3` (8.3 MB), `/tmp/nrc-tts-4919912.mp3` (8.1 MB)
- `ffprobe` output confirming MP3 format, 96 kbps mono, duration ~11 min
- HTTP headers confirming Cloudflare CDN, Range support, no auth
