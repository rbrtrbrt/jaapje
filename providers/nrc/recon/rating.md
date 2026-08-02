# B7 — Confidence / Coverage Rating

**Provider**: NRC.nl
**Date**: 2026-06-22

## Overall confidence: **HIGH**

The NRC binding is fully reconnoitred across all B-step areas. Every operation the Provider Module needs has a verified data source with replay evidence. No area is partial or blocked.

## Per-area rating

| Recon area | File | Confidence | Evidence basis |
|---|---|---|---|
| Access & auth (B1) | `login.md` | **High** | CAS flow fully traced; session cookie identified & verified; subscription_type flip confirmed |
| Backend API surface (B2) | `api.md` | **High** | 9 endpoint groups classified; all replayed via curl with/without cookie; krant data API is a major public-JSON find |
| Edition & section structure (B3) | `edition-structure.md` | **High** | Both taxonomies captured (print katernen + website nav); all 10 website routes verified 200; edition URL pattern confirmed |
| Content delivery (B4) | `content-delivery.md` | **High** | SSR HTML body + JSON-LD metadata verified across 3 articles; TTS audio discovered & verified (public MP3, 92% coverage) |
| Selectors (B5) | `selectors.md` | **High** | 3 runtime selectors verified across 3+ articles; JSON-LD subtypes catalogued; no browser selectors needed at runtime |
| ToS / rate limits (B6) | `tos.md` | **High** for ToS, **Medium** for rate limits | robots.txt + Leveringsvoorwaarden captured; CDSM reservation noted; no explicit rate limit headers found |
| Watermarking / DRM | `tos.md` | **N/A** (confirmed absent) | No DRM on text or audio; no personal watermark on TTS MP3s |

## No silent partial areas

All gaps are explicitly flagged:

1. **Rate limits (medium confidence)**: no explicit `X-RateLimit-*` headers or documented limits found. NRC could impose undocumented IP-based throttling not observed during this short recon. **Mitigation**: module enforces a conservative self-imposed rate limit (1 req/2s).

2. **TTS audio URL not derivable (medium stability)**: the TTS MP3 filename timestamp (`4930367-20260622-073333.mp3`) does not match any JSON-LD date field. The URL must be scraped from `<dmt-audioplayer src="...">` in the article HTML — a UI/DOM contract, less stable than an API field. **Mitigation**: if the selector breaks, fall back to body text + Gemini TTS.

3. **Subscription tier scope**: recon verified `abonnee_digitaal_papier_deeltijd` (part-time digital+print). Full-access behaviour for other tiers (e.g. digital-only, full-rate) is not verified. The `subscription_type` field in Parsely pings and `login-status` permissions array are the authoritative access determinants.

4. **robots.txt vs krant data API**: `/de/data/NH/` is not explicitly disallowed, but the CDSM preamble's general reservation against "extraction, scraping, automatic data collection" could be read to cover it. **Flagged for Integrator decision** (E4).

5. **Sport section has no website route**: `articleSection: "sport"` appears in JSON-LD, but there is no `/index/sport/` route. Sport articles are reachable via the krant data API and search, but not via a section index page. **Not a gap** — the krant API covers it.

## "Resists automation" assessment

**NRC does not resist automation.** No anti-bot challenges, no CAPTCHAs, no Cloudflare managed challenges, no JS-proof-of-work. The CAS login is a plain form POST. Article bodies are server-rendered HTML. The krant data API is public JSON. TTS audio is public MP3.

The only friction is the paywall on article body text — and that is cleanly handled by the session cookie. No fallback/flag path is needed for automation resistance.

## Coverage of canonical CLI operations

| Operation (planned) | Data source | Confidence | Notes |
|---|---|---|---|
| `list editions` | `GET /de/data/NH/` (public JSON) | High | No auth needed |
| `get edition` (sections + article list) | `GET /de/data/NH/YYYY/MM/DD/` (public JSON) | High | Full print structure |
| `get article` (body text) | `GET /nieuws/...` + `.googlebot-article-content` (SSR HTML) | High | Requires session cookie |
| `get article` (TTS audio) | `GET /nieuws/...` + `dmt-audioplayer[src]` → public MP3 | High | 92% coverage; fallback to body text |
| `search` | `GET /nrseek/search/keyword?query=` (cookie-auth JSON) | High | Returns hits with metadata |

All five planned operations have verified data sources. No operation is blocked or partial.

## Verify gate

Rating stated (HIGH) with per-area evidence. No silent partial areas — all gaps explicitly flagged with mitigations. "Resists automation" path assessed: NRC does not resist; no fallback needed.
