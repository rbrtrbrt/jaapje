# B6 — ToS / Rate Limits / Watermarking / DRM Recon

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `nrc-recon` (authenticated)

## ToS posture

### Source documents

1. **robots.txt** (`https://www.nrc.nl/robots.txt`) — the most explicit and legally-grounded statement.
2. **Leveringsvoorwaarden** (`https://www.nrc.nl/leveringsvoorwaarden/`) — NRC's general terms (30,709 chars, 3 parts: general, consumer, business).

### robots.txt preamble (key finding)

The robots.txt opens with an explicit rights reservation and a CDSM Directive citation:

> All copyrights, neighbouring rights and database rights in the content and layout of this website/app are explicitly reserved and are for personal, non-commercial use only. In accordance with Article 4 of the Directive on Copyright in the Digital Single Market (CDSM) and its transposition into the law of the applicable Member State, all content of this website on which it is made available is not to be used for the purposes of text and data mining, extraction, scraping and/or the use of programs or robots for automatic data collection and/or extraction of digital data, whether for machine learning or artificial intelligence purposes or otherwise.

This is an explicit opt-out under EU Article 4 CDSM (Copyright in the Digital Single Market), reserving rights against text/data mining and automated extraction.

### robots.txt Disallow rules (general `User-agent: *`)

| Path | Disallowed | Impact on Provider Module |
|---|---|---|
| `/data/` | Yes | Blocks `/data/fragments/*` (listing fragments) — not used by module |
| `/de/data/s3/` | Yes | Blocks edition download URLs (epub/mobi/pdf) — not used by module |
| `/paywall-api/` | Yes | Blocks Zephr paywall API — not called by module directly |
| `/search/` | Yes | Blocks search HTML page — but the search **JSON API** (`/nrseek/search/keyword`) is NOT in the disallow list |
| `/preview/` | Yes | Preview pages — not used |
| `/*/appview` | Yes | App view pages — not used |

**Critical**: `/de/data/NH/` (the krant edition data API) is **not explicitly disallowed** — it's not under `/data/` (it starts with `/de/data/`), and `/de/data/s3/` only blocks S3 download paths. However, the **preamble's general reservation** against "extraction, scraping and/or the use of programs or robots for automatic data collection" could be read to cover it.

### robots.txt AI bot blocklist

NRC blocks a comprehensive list of AI/crawler user-agents (118-line robots.txt). Blocked bots include: GPTBot, ClaudeBot, Claude-Web, Claude-User, PerplexityBot, Google-Extended, anthropic-ai, cohere-ai, MistralAI-User, Amazonbot, CCBot, Diffbot, Scrapy, and ~80 others.

Jaapje's module does not identify as any of these bots — it uses `curl_cffi` with a browser-like user-agent and a legitimate subscriber session cookie. The blocklist targets AI training crawlers, not authenticated subscriber access.

### Leveringsvoorwaarden — key clauses

**Article 1.10 (consumer) / 1.11 (business)** — personal use restriction:
> Het recht om gebruik te maken van de Diensten [...] en gebruik te maken van de aldaar opgenomen informatie is persoonlijk gebonden aan de Abonnee en mag niet aan derden worden overgedragen, in gebruik gegeven, verhuurd of op andere wijzen aan derden afgestaan worden, dan wel met derden gedeeld worden. Voor de toepassing van dit artikel wordt onder derden niet begrepen natuurlijke personen die behoren tot de huiselijke kring van de Abonnee, die de Diensten gebruiken voor persoonlijke en niet commerciële doeleinden.

Translation: subscription rights are personal to the subscriber and may not be transferred/shared with third parties. **Exception**: members of the subscriber's household using services for personal, non-commercial purposes are not "third parties."

**Article 7.5** — prohibition on harmful use:
> De Abonnee dient zich te onthouden van elk gebruik van de Diensten dat onrechtmatig is of schadelijk kan zijn voor de belangen van de Uitgever [...] De Abonnee zal de Diensten niet gebruiken op een manier die de Diensten en alle daaraan gekoppelde netwerken zou kunnen uitschakelen, overbelasten, benadelen, of die de gebruikerservaring van elke willekeurige gebruiker van de Diensten op negatieve wijze zou kunnen beïnvloeden.

Translation: subscriber must refrain from any use that is unlawful or harmful to the publisher's interests, including overloading the services/networks or negatively affecting other users' experience.

**Article 1.9 (business part III)** — IP survives termination:
> Bij beëindiging van de Abonnementsovereenkomst [...] blijven alle bepalingen uit de Algemene Voorwaarden inzake de geheimhouding en intellectuele en industriële eigendom in stand.

## Rate limits

**No explicit rate-limit headers observed.** Article fetches (`GET /nieuws/...`) return no `X-RateLimit-*`, `Retry-After`, or `429` headers.

**No documented rate limit** in the Leveringsvoorwaarden. Article 7.5's prohibition on "overbelasting" (overloading) is the closest clause — it's a general "don't harm the service" clause, not a numeric limit.

**Observed behaviour**: during recon, ~15 article fetches + ~12 TTS MP3 checks were performed in quick succession with no throttling, ban, or challenge. NRC does not appear to impose aggressive rate limits on authenticated subscriber sessions.

**Recommendation for the module**: enforce a conservative self-imposed rate limit (e.g. 1 request/2s) as a courtesy, since the ToS prohibits "overbelasting." The spike's rule (enforce provider-specific rate limits by default) applies — but NRC's limit is undefined, so the module should be conservative rather than probing for the ban threshold.

## Watermarking

**N/A for text.** NRC article text contains no digital watermarking. The TTS audio MP3s have an `encoder: Lavf58.45.100` tag (FFmpeg) but no personal watermark or account-identifying metadata (verified via `ffprobe`). The article body HTML is not watermarked.

This contrasts with Passend Lezen (#2), where downloaded ZIP MP3s carry a personal watermark traceable to the account.

## DRM

**N/A.** No DRM on article text or TTS audio. No Widevine/PlayReady, no encrypted content, no license server. TTS MP3s are plain MPEG Layer III. Article text is plain HTML.

## Integrator's per-clause ToS decision

> **Filled in step E4 per the spike's rule: ToS not honoured by default; Integrator decides per clause.**

The following clauses are candidates for the Integrator's decision (to be recorded in E4):

| Clause | Posture | Consideration |
|---|---|---|
| CDSM Article 4 reservation (robots.txt preamble) | Prohibits automated extraction | Jaapje serves a single blind End User who is a paying subscriber. The extraction is for accessibility (TTS playback), not data mining or ML training. |
| Article 1.10 — personal use only | Prohibits sharing with third parties | Jaapje is a single-device, single-user system in the subscriber's household. The "huiselijke kring" exception may apply. |
| Article 7.5 — no overloading | Prohibits overloading the service | Module enforces a conservative rate limit (self-imposed). |
| robots.txt `/search/` disallow | Blocks search HTML page | The search JSON API (`/nrseek/search/keyword`) is not in the disallow list. Module uses the API, not the HTML page. |
| robots.txt `/data/` disallow | Blocks listing fragments | Module does not use listing fragments. |
| robots.txt `/de/data/s3/` disallow | Blocks edition downloads | Module does not download epub/mobi/pdf. |
| robots.txt `/de/data/NH/` (krant data API) | Not explicitly disallowed | Used by module for edition/section structure. Preamble's general reservation may cover it. |
| AI bot blocklist | Blocks AI crawlers | Module uses a subscriber session, not an AI crawler user-agent. Not applicable. |

## Verify gate

ToS posture recorded (CDSM reservation + Leveringsvoorwaarden key clauses). Rate limit stated (none explicit; self-imposed conservative limit recommended). Watermarking/DRM: N/A for text, stated. Integrator's per-clause decision left for E4.

## Confidence

**High** for ToS posture (robots.txt + Leveringsvoorwaarden both captured). **Medium** for rate limits (no explicit limit found, but absence of headers is not proof of absence — NRC could impose IP-based throttling not observed during this short recon session).
