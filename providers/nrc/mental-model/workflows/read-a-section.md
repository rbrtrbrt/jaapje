# Workflow — Read a Specific Section

**End User intent**: "Lees het binnenland van vandaag voor" — one katern of a (default: today's) Edition, read aloud in order.

## Steps

### Step 1 — Resolve the Edition

- **pre**: the device clock is set; the caller named a Section (or it defaults to none yet).
- **do**: if no date given, call **O1 (List Editions)** and take the most recent as today; if a date is given, use it directly as the Edition identity.
- **post**: an Edition identity `(NRC, <edition date>)` is in hand.
- **fail**: `NetworkError` / `ServerError` / `DriftError` / `NotFoundError` (explicit date with no Edition).
- **recover**: on `NotFoundError` for an explicit date, report "er verschijnt geen krant op die datum"; do not silently substitute today.
- **evidence**: `recon/api.md` §1 — `GET /de/data/NH/` (recent editions) and `GET /de/data/NH/YYYY/MM/DD/` (edition detail).

### Step 2 — Get the Edition's Sections

- **pre**: an Edition identity is in hand.
- **do**: call **O2 (Get Edition)**; confirm the named Section exists among the katernen.
- **post**: the Section is known to exist (or not) in this Edition.
- **fail**: `NotFoundError` (no Edition) / `DriftError` (zero Sections).
- **recover**: as in O2.
- **evidence**: `recon/api.md` §1 — `sections[]` lists the katernen with names and ordering.

### Step 3 — List the Articles in the Section

- **pre**: the Section exists in the Edition.
- **do**: call **O3 (List Articles in Section)**.
- **post**: an ordered list of Article metadata for the katern is in hand.
- **fail**: `ArgumentError` (Section name not a print katern — e.g. `Den Haag`) / `EmptyResultError` (Section exists but is bare today) / `DriftError`.
- **recover**: on `ArgumentError`, suggest the print katernen the reader might have meant; on `EmptyResultError`, report "in dat katern staat vandaag niets" (a legitimate empty answer, not an error).
- **evidence**: `recon/edition-structure.md` §"Print katernen" (the eleven katernen) and §"The two taxonomies" (Sport has no website index but is a valid katern via the Edition data); `recon/api.md` §1 (Section→Article membership in the same feed).

### Step 4 — Announce and read the Articles in order

- **pre**: a non-empty Article list is in hand.
- **do**: announce each Article's Headline in order; for the chosen Article, call **O5 (Get Luister-versie)** first, falling back to **O4 (Get Body)** + Gemini TTS on `EmptyResultError`.
- **post**: the Article is playing or being synthesised.
- **fail**: `AuthError` (O4) / `NotFoundError` / `DriftError` (no Body and no Luister-versie on a text-bearing Article).
- **recover**: on `AuthError`, re-authenticate and retry O4 once; on `DriftError`, skip the Article with a spoken notice rather than a silent gap.
- **evidence**: `recon/content-delivery.md` §"Pre-recorded TTS audio" and §"Full body available authenticated"; `recon/selectors.md` §1, §2.

## Verify gate
Every `do` edge has a non-empty `evidence` pointer. ✓
