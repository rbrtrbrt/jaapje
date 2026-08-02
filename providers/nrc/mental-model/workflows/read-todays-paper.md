# Workflow — Read Today's Paper

**End User intent**: "Lees me de krant van vandaag voor" — hear the front and lead stories of the current Edition.

## Steps

### Step 1 — Resolve "today" to an Edition identity

- **pre**: the device clock is set (CET/CEST, the NRC publication timezone).
- **do**: call **O1 (List Editions)**; take the first (most recent) Edition as "today."
- **post**: an Edition identity `(NRC, <edition date>)` is in hand.
- **fail**: `NetworkError` / `ServerError` / `DriftError` per O1.
- **recover**: if O1 is unreachable, fall back to today's calendar date as the Edition date and proceed to O2; if O2 also fails, report "ik kan de krant van vandaag niet bereiken" (do not claim an empty paper).
- **evidence**: `recon/api.md` §1 — `GET /de/data/NH/` returns the recent-edition array with `published_at` and `href`.

### Step 2 — Get the Edition's Sections and lead stories

- **pre**: an Edition identity is in hand.
- **do**: call **O2 (Get Edition)**; read the Section list and the curated lead-story picks (`paperheadlines`).
- **post**: the ordered katernen and the Lead stories of the Voorpagina are known.
- **fail**: `NotFoundError` (no Edition on the date) / `DriftError` (zero Sections) per O2.
- **recover**: on `NotFoundError`, step the date back one day and retry once (the Edition may not yet be published early in the morning); on `DriftError`, report the Edition unreadable rather than fabricating a Section list.
- **evidence**: `recon/api.md` §1 — `GET /de/data/NH/YYYY/MM/DD/` returns `sections[]` and `paperheadlines[]` in one public-JSON call.

### Step 3 — Surface the Voorpagina's Lead stories to the reader

- **pre**: the Lead stories are known.
- **do**: announce the Lead stories by Headline (and Kicker if present); offer to read one. This is a presentation step — no fetch yet.
- **post**: the reader has chosen a Lead story (or declined).
- **fail**: none (presentation only).
- **recover**: n/a.
- **evidence**: `recon/edition-structure.md` §"Voorpagina concept" and §"Lead story" — the front is the editor's curated picks, not the homepage stream.

### Step 4 — Read the chosen Lead story aloud

- **pre**: the reader chose a Lead story (an Article identifier).
- **do**: call **O5 (Get Luister-versie)** first; if present, hand the audio address to AudioHAL. If O5 returns `EmptyResultError`, call **O4 (Get Body)** and feed the Body to Gemini TTS.
- **post**: the Article is playing (Luister-versie) or being synthesised (Body → TTS).
- **fail**: `AuthError` (O4, no session) / `NotFoundError` (Article gone) / `DriftError` (no Body and no Luister-versie on a text-bearing Article).
- **recover**: on `AuthError`, re-authenticate and retry O4 once; on `DriftError` with neither Body nor Luister-versie, report "dit artikel kan ik niet voorlezen" (do not return a silent empty Body — invariant A3).
- **evidence**: `recon/content-delivery.md` §"Pre-recorded TTS audio" (Luister-versie public, 92% coverage) and §"Full body available authenticated" (Body subscriber-gated); `recon/selectors.md` §1, §2.

## Verify gate
Every `do` edge has a non-empty `evidence` pointer. ✓ (Steps 1, 2, 4 carry evidence; Step 3 is presentation-only and cites the Voorpria concept evidence.)
