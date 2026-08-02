# C4 — Business Rules

Each rule names a behaviour of the printed-edition domain and points to the recon evidence that established it. Rules are stated in print vocabulary; the evidence pointers name the recon file and section where the website mechanics were observed.

---

## R1 — Edition identity is the masthead date, not the filing time

An Edition is identified by the date printed on the masthead. Articles filed during the day land in the *next morning's* Edition. The mental model therefore keys "today's paper" on the Edition date, never on an Article's publication timestamp.

- **Evidence**: `recon/edition-structure.md` §"Edition rollover (today vs. archive)" — the Edition dated 2026-06-22 contains Articles with publication timestamps of 2026-06-21.
- **Consequence**: when the End User says "lees het binnenland van vandaag," "vandaag" resolves to today's Edition date, and the Articles returned may have been filed yesterday.

---

## R2 — The mental model follows the print katernen, not the website navigation

The Section taxonomy is the eleven print katernen (Voorpagina, In het nieuws, Binnenland, Buitenland, Commerciële Uiting, Economie, Sport, Wetenschap, Opinie, Achterpagina, Cultuur). The website's own section set (which adds Den Haag, Boeken, Leven, Carrière and omits Sport from its navigation) is a derivative convenience and is not the mental model.

- **Evidence**: `recon/edition-structure.md` §"The two taxonomies (key decoupling finding)" — the two taxonomies are listed side by side with their mismatches.
- **Consequence**: asking for Section `Sport` is valid (it is a print katern reachable via the Edition data) even though it has no website index. Asking for `Den Haag` is `ArgumentError` — it is not a Section of this mental model.

---

## R3 — The website homepage is not the Voorpagina

The Voorpagina is the editor-curated front of the Edition. The website homepage is a continuous-news stream ("Niet te missen", latest, most-read) that overlaps with but does not equal the Voorpagina.

- **Evidence**: `recon/edition-structure.md` §"Voorpagina concept".
- **Consequence**: the intent "wat staat er op de voorpagina?" resolves to the Edition's Voorpagina katern (O3), never to the website homepage.

---

## R4 — The Body is subscriber-gated; the Luister-versie is not

The written Body of a subscriber-only Article is delivered only to a logged-in subscriber (the paywall resolves server-side). The pre-recorded spoken rendering (Luister-versie) of the same Article is public — no session required to fetch the audio itself.

- **Evidence**: `recon/content-delivery.md` §"Full body available authenticated" (Body truncated without cookie) and §"Pre-recorded TTS audio" → "Auth boundary" (MP3 is public, 200 with and without cookie).
- **Consequence**: O4 (Get Body) requires a valid session and raises `AuthError` without one; O5 (Get Luister-versie) does not. The fallback chain is: Luister-versie first (zero-latency, professional narration), Body + Gemini TTS when no Luister-versie exists.

---

## R5 — The Article identifier is immutable; Correcties evolve the Article

A Correctie updates the Headline, Body, and `dateModified` of an Article but never its `a<digits>` identifier. The human-readable address (derived from the headline) may change; the identifier does not.

- **Evidence**: `recon/edition-structure.md` §"Article identity" (the `a<numeric>` suffix is the stable identity, surviving headline and correction changes); `recon/content-delivery.md` §"Article metadata" (`dateModified` advances on revision).
- **Consequence**: the module keys every fetch off the Article identifier. Re-fetching an identifier after a Correctie returns the evolved Article, not a new one.

---

## R6 — A bare Section is a legitimate empty answer

A Section may exist in an Edition yet hold no Articles that day (e.g. `Wetenschap` on a day with no science filing). This is not an error — it is an honest "nothing in that katern today."

- **Evidence**: `recon/edition-structure.md` §"Print katernen" (all eleven katernen are part of every Edition's structure); the krant data feed lists Sections independently of whether they contain Articles.
- **Consequence**: O3 raises `EmptyResultError`, not `NotFoundError`, for a Section that exists but is bare. This prevents a silent empty list masquerading as success.

---

## R7 — Commerciële Uiting is never read aloud

The advertisements katern is part of the Edition structure but is not editorial content. It is listed for completeness and skipped when surfacing Articles for reading.

- **Evidence**: `recon/edition-structure.md` §"Print katernen" — row 5, "Ads (not editorial)."
- **Consequence**: O3 may omit Commerciële Uiting from its default Article listing, or return it flagged as non-editorial, but never reads its contents aloud.

---

## R8 — The archive reaches back to 1970; older dates have no Edition

Editions exist in the archive from 1970 onward. A date before 1970 (for the NRC Title) has no Edition — it is not an empty Edition, it is no Edition at all.

- **Evidence**: `recon/edition-structure.md` §"Archive depth" (the archive year dropdown starts at 1970).
- **Consequence**: O1/O2 treat a pre-1970 date as `NotFoundError` (no Edition) for the NRC Title. Historical Titles (`Algemeen Handelsblad`, `Nieuwe Rotterdamsche Courant`) exist only in the archive and only up to the 1970 merger.

---

## R9 — "Today's Articles" and "today's Edition" are different concepts

Articles filed today may not yet be in any printed Edition (they land in tomorrow's). The End User's print mental model tracks the Edition date; a request for "today's paper" returns today's Edition (containing yesterday's filings), not a live stream of today's filings.

- **Evidence**: `recon/edition-structure.md` §"Edition rollover (today vs. archive)" — "the two concepts diverge."
- **Consequence**: there is no operation for "Articles published today" in the mental model. The continuous-news stream (website homepage) is explicitly out of scope (see `ubiquitous-language.md` — the homepage is not an aggregate).
