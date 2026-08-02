# D3 — Forced Strategy Note

For each operation (O1–O6 from `mental-model/operations.md`), this note records the **chosen data source**, its **contract level** on the strategy ladder (from `recon/api.md` §"Strategy ladder"), the **observed evidence**, and — where a less-stable rung is chosen — an explicit justification of why every more-stable alternative is unsuitable.

The strategy ladder (most → least stable):
1. **Public API** — no auth, stable contract.
2. **Cookie-authenticated API** — requires session, JSON.
3. **UI/DOM (visible-UI contract)** — SSR HTML + selectors (SEO-facing selectors more stable than ad-hoc).
4. **Internal intercept** — undocumented, discovered via network inspection.

**The forbidding rule**: a stable UI/DOM implementation must not be "upgraded" to an undocumented internal API. If a less-stable rung is chosen, every more-stable alternative must be shown unsuitable.

---

## Operation → source map

| Op | Verb | Chosen source | Contract level | Auth | Evidence |
|---|---|---|---|---|---|
| O1 | `list editions` | `GET /de/data/NH/` | **Public API** (rung 1) | None | `recon/api.md` §1 — identical response with/without cookie (296 KB JSON both ways) |
| O2 | `list sections` / `get edition` | `GET /de/data/NH/YYYY/MM/DD/` | **Public API** (rung 1) | None | `recon/api.md` §1 — 11 sections, 23 pages, 35+ article boxes, public |
| O3 | `list articles` | Derived from O2's response | **Public API** (rung 1) | None | `recon/api.md` §1 — Section→Article membership is in the same Edition-detail JSON; no separate fetch |
| O4 | `get` (Body) | `GET /nieuws/...` + `.googlebot-article-content p` | **UI/DOM, visible-UI** (rung 3, SEO-facing) | Cookie | `recon/api.md` §4, `recon/selectors.md` §1, `recon/content-delivery.md` §"Full body available authenticated" |
| O5 | `play` (Luister-versie) | URL: `GET /nieuws/...` + `dmt-audioplayer[src]`; MP3: `GET static.nrc.nl/tts/...` | URL: **UI/DOM, visible-UI** (rung 3, product-feature-facing); MP3: **Public API** (rung 1) | Cookie (to fetch HTML for URL); none on MP3 | `recon/api.md` §4, `recon/selectors.md` §2, `recon/content-delivery.md` §"Pre-recorded TTS audio" |
| O6 | `search` | `GET /nrseek/search/keyword?query=` | **Cookie-authenticated API** (rung 2) | Cookie | `recon/api.md` §2 — JSON with `hits[]`, returns results only when authenticated |

**Supporting call** (not a core operation): session-validity check via `GET /login-status` — Cookie-authenticated API (rung 2), used before O4/O6 to verify the cached session before fetching gated content (`recon/api.md` §3).

---

## Justifications for less-stable rungs

### O4 — Body: UI/DOM (rung 3), not a higher rung

The Body is fetched from server-rendered HTML via the `.googlebot-article-content` selector. This is rung 3, not rung 1 or 2. Why no higher rung is available:

- **No public JSON content API exists.** B4 probed `papi/api/v2/article/a<ID>` → `{"detail":"Not Found"}`. The `papi` prefix is user-data (favorites, history, settings), not content (`recon/content-delivery.md` §"Content delivery mechanism"). There is no `GET /api/article/<id>` returning the body as JSON.
- **The krant data API (rung 1) carries article *metadata* but not the *body*.** The Edition-detail JSON lists headlines, bylines, clippings, and PDF references — not the full article text. The body is only in the article's own HTML.
- **Listing fragments (`/data/fragments/*`) are HTML snippets, not article bodies** (rung 4, internal intercept) — and they are disallowed by robots.txt (`recon/tos.md`).

**Why this UI/DOM choice is more stable than it appears**: the `.googlebot-article-content` selector is **named in the page's JSON-LD** (`hasPart[0].cssSelector`) — a semi-documented, SEO-facing contract (`recon/content-delivery.md` §"Content delivery mechanism", `recon/selectors.md` §1). This raises O4 above an ad-hoc scrape to a *visible-UI contract with evidence backing*. The selector exists for Googlebot, not for layout; changing it would harm NRC's own SEO.

**What we did NOT choose (the forbidding rule)**: we do **not** call the Zephr paywall API (`POST /paywall-api/api/zephr`, rung 4 internal intercept) to decide access. The SSR HTML already contains the resolved result — the full Body when the session cookie grants access. Calling the paywall API directly would be an "upgrade" from a stable visible-UI contract to an undocumented internal endpoint, which the strategy ladder forbids.

### O5 — Luister-versie: two-stage source (URL discovery at rung 3, MP3 download at rung 1)

O5 has two stages: (1) discover the MP3 URL, (2) download the MP3 to SSD with progressive playback (per Integrator decision D2/5). Each stage sits on a different rung.

**Stage 1 — URL discovery: UI/DOM (rung 3).** The audio address is read from the `dmt-audioplayer[src]` attribute in the article HTML. Why no higher rung for URL discovery:

- **The audio URL is NOT in JSON-LD.** The `NewsArticle` structured data has no `audio`/`tts`/`spoken` field (`recon/content-delivery.md` §"No JSON-LD field"). The URL exists only in the DOM.
- **The audio filename is not derivable** — the timestamp (`4930367-20260622-073333.mp3`) matches no JSON-LD date field (`recon/content-delivery.md` §"URL is NOT derivable"). It cannot be constructed; it must be read from the HTML.
- **No API returns the audio URL.** The krant data API (rung 1) does not include a TTS/audio field per article.

**Stage 2 — MP3 download: Public API (rung 1).** Once the URL is known, the MP3 is fetched from `static.nrc.nl/tts/...` — a public, no-auth, seekable (HTTP Range) Cloudflare-cached MP3 (`recon/content-delivery.md` §"Audio delivery"). This is the highest rung. The module downloads to a deterministic SSD path (`/home/jaapje/cache/nrc/<article_id>.mp3`) and hands the local path to AudioHAL for progressive playback.

**Stability caveat**: the rung-3 part (URL discovery via `dmt-audioplayer[src]`) is the least stable of the chosen sources — unlike O4's selector (SEO-facing, named in JSON-LD), the `dmt-audioplayer` element is a *product-feature* custom element. **Mitigation** (recorded in `pitfalls.md` P2 and `rating.md` gap 2): if the selector breaks, the module falls back to O4 (Body + Gemini TTS). The drift canary (H2) monitors this selector's presence. The rung-1 part (MP3 download) is maximally stable — the file format and CDN hosting are standard.

---

## Sources considered and rejected

| Source | Rung | Why rejected |
|---|---|---|
| `papi/api/v2/article/<id>` | 2 (cookie-auth) | Returns `{"detail":"Not Found"}` — user-data API, not content (`recon/content-delivery.md`). |
| `/data/fragments/latest-news` etc. | 4 (internal intercept) | HTML fragments for homepage progressive enhancement, not article data; disallowed by robots.txt (`recon/tos.md`). |
| Section index HTML (`/index/<section>/`) | 3 (UI/DOM) | Replaced by the krant data API (rung 1) for O3 — the API is more stable and structured than scraping 51 article links from a section index (`recon/api.md` §5). |
| `POST /paywall-api/api/zephr` | 4 (internal intercept) | The paywall decision API. Not called directly — the SSR HTML resolves access. Calling it would violate the "no upgrade to internal API" rule. |
| Edition downloads (`/de/data/s3/<token>/...`) | 1 (public, signed URL) | epub/mobi/pdf — out of scope (Jaapje reads aloud, does not render editions); disallowed by robots.txt (`recon/tos.md`). |

---

## No internal-unstable (rung 4) sources chosen

**No operation uses a rung-4 (internal intercept) source.** The two UI/DOM choices (O4, O5) are rung 3. The ladder is climbed as high as the available sources allow for each operation:

- O1/O2/O3 reach rung 1 (Public API) — the highest.
- O6 reaches rung 2 (Cookie-authenticated API).
- O4/O5 reach rung 3 (UI/DOM visible-UI) — and no higher rung exists for body/audio content, as justified above.

No justification paragraph for a rung-4 choice is needed because none was made. The binding never depends on an undocumented internal endpoint.

---

## Verify gate

Every operation has a contract-level + evidence row (table above). The two rung-3 choices (O4, O5) each have a justification paragraph showing why no higher rung is available. No rung-4 (internal-unstable) source is chosen; the rejected-sources table records what was considered and why it was refused.
