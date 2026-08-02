# Workflow — Find Articles by Topic

**End User intent**: "Zoek artikelen over drones" — keyword search across the Title's archive.

> **Scope caveat**: whether `search` ships in v1 is decided by the Integrator scope dialog (D2). This workflow is modelled for completeness; D2 may defer it.

## Steps

### Step 1 — Validate the query

- **pre**: the caller supplied a free-text query.
- **do**: confirm the query is non-empty after trimming; else raise `ArgumentError` before any fetch.
- **post**: a non-empty query string is in hand.
- **fail**: `ArgumentError` (`nrc.argument`) — empty/whitespace query.
- **recover**: prompt the reader for a search term.
- **evidence**: `recon/api.md` §2 — the search feed takes `?query=<q>`; an empty query is rejected client-side per the operation contract (O6).

### Step 2 — Ensure a valid subscriber session

- **pre**: the search feed is subscriber-gated.
- **do**: verify the cached session (the login-status check); if invalid, re-authenticate.
- **post**: a valid `nrcnl_session_id` is held.
- **fail**: `AuthError` (`nrc.auth`) — session absent/expired and re-auth failed.
- **recover**: report "ik kan niet inloggen bij NRC"; do not fall back to an unauthenticated search (it returns no results).
- **evidence**: `recon/api.md` §2 (search is cookie-authenticated) and §3 (`GET /login-status` returns `{}` unauthenticated); `recon/login.md` §"Session persistence" (`nrcnl_session_id`, ~31-day expiry).

### Step 3 — Run the search

- **pre**: a valid session and a non-empty query.
- **do**: call **O6 (Search)**; receive the `hits[]` array.
- **post**: a list of Article matches (identifier, headline, byline, publication date, section) is in hand.
- **fail**: `EmptyResultError` (zero matches — a legitimate empty answer) / `DriftError` (response not JSON / no `hits[]`) / `RateLimitError` / `NetworkError` / `ServerError`.
- **recover**: on `EmptyResultError`, report "geen artikelen gevonden over <query>"; on `DriftError`, report the search as unavailable rather than returning a silent empty list.
- **evidence**: `recon/api.md` §2 — `GET /nrseek/search/keyword?query=<q>` returns `{hits[], total, facets}`.

### Step 4 — Offer to read a match

- **pre**: a non-empty match list.
- **do**: announce the matches by Headline and publication date; for a chosen match, call **O5 (Get Luister-versie)** first, falling back to **O4 (Get Body)** + Gemini TTS.
- **post**: the chosen Article is playing or being synthesised.
- **fail**: `AuthError` / `NotFoundError` / `DriftError` as in the other workflows.
- **recover**: as in `read-todays-paper.md` Step 4.
- **evidence**: `recon/content-delivery.md` §"Pre-recorded TTS audio" and §"Full body available authenticated"; `recon/selectors.md` §1, §2.

## Verify gate
Every `do` edge has a non-empty `evidence` pointer. ✓
