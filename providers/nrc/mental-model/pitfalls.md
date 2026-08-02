# C6 — Pitfalls

Durable failure modes the Provider Module must defend against. Each pitfall has a **named detection signal** — a concrete, checkable condition the module tests for — so the failure is caught and raised as a typed error (never a silent empty result).

---

## P1 — Paywall denies the Body despite a cached session

The cached `nrcnl_session_id` may have expired (the ~31-day window lapses) or the subscription tier may not cover a given Article. The fetch succeeds (HTTP 200) but the Body container is empty or holds only the Lead.

- **Detection signal**: `BODY_TRUNCATED_ON_PREMIUM_ARTICLE` — the Article's JSON-LD marks `isAccessibleForFree: false` (subscriber-only), but the named Body container holds ≤1 paragraph (the Lead only).
- **Typed error**: `AuthError` (`nrc.auth`).
- **Recovery**: re-authenticate, retry O4 once; if still truncated, report the Article as unreadable to this account.
- **Evidence**: `recon/content-delivery.md` §"Paywall truncation behaviour"; `recon/login.md` §"Session persistence".

---

## P2 — The Luister-versie address is not derivable

The spoken-audio filename embeds a generation timestamp that matches no JSON-LD field, so the address cannot be constructed from metadata — it must be read from the Article's HTML. If the audio-player element's selector drifts, O5 cannot find the audio even when it exists.

- **Detection signal**: `AUDIO_PLAYER_MISSING_ON_KNOWN_AUDIO_ARTICLE` — the krant Edition data marks the Article's `article_type ≠ illustratie` (it should have audio), but the audio-player element is absent from the fetched HTML.
- **Typed error**: `DriftError` (`nrc.drift`) → health `suspect`; O5 falls back to `EmptyResultError` so the caller proceeds to O4 (Body + Gemini TTS).
- **Recovery**: fall back to the Body + Gemini TTS (workflow `listen-to-an-article.md` Step 3).
- **Evidence**: `recon/content-delivery.md` §"URL is NOT derivable — must be scraped from SSR HTML"; `recon/selectors.md` §2.

---

## P3 — JSON-LD `@type` exact-match silently drops most Articles

NRC uses schema.org subtypes (`BackgroundNewsArticle`, `AnalysisNewsArticle`, `ReportageNewsArticle`, `OpinionNewsArticle`, …) in addition to the base `NewsArticle`. An exact `@type == "NewsArticle"` check silently drops every Article typed as a subtype — a classic silent-failure trap.

- **Detection signal**: `JSONLD_TYPE_EXACT_MATCH` — code or selectors that compare `@type` with `== "NewsArticle"` rather than matching the `NewsArticle` suffix. (A static forbid-list check in F6.)
- **Typed error**: this is a forbid-list violation (F6), raised as `DriftError` at development time; at runtime the parser matches `*NewsArticle` (suffix), so no Articles are dropped.
- **Recovery**: n/a (prevented by construction); the forbid-list test asserts the suffix match.
- **Evidence**: `recon/selectors.md` §3 — the subtype catalogue; `docs/learnings.md` §6 (the "schema.org subtypes exist and will break exact-match parsing" lesson).

---

## P4 — "Today" resolves to the wrong Edition because of the rollover timezone

Articles filed today land in tomorrow's printed Edition. A naive "today = today's Articles" gives the reader yesterday's news (today's Edition contains yesterday's filings) or nothing (if queried before the morning Edition publishes). The mental model keys on the Edition date in the NRC publication timezone (CET/CEST), not the Article timestamp.

- **Detection signal**: `EDITION_DATE_MISMATCH` — the most-recent Edition's date (from O1) is earlier than the device's "today" in CET/CEST, indicating the morning Edition has not yet published.
- **Typed error**: `NotFoundError` (`nrc.not_found`) only if a caller insists on a not-yet-published date; otherwise the workflow steps the date back a day.
- **Recovery**: in `read-todays-paper.md` Step 2, on `NotFoundError` step the date back one day and retry once.
- **Evidence**: `recon/edition-structure.md` §"Edition rollover (today vs. archive)"; `rules.md` R1, R9.

---

## P5 — The website homepage is mistaken for the Voorpagina

The website homepage is a continuous-news stream, not the editor-curated front. Routing "wat staat er op de voorpagina?" to the homepage gives the reader the wrong content (latest/most-read, not the editor's picks).

- **Detection signal**: `HOMEPAGE_USED_AS_VOORPAGINA` — a workflow or skill example that targets the website root for a Voorpagina intent, rather than the Edition's Voorpagina katern via O2/O3. (A review-time check on the skill file, G1.)
- **Typed error**: n/a (a correctness defect, prevented by routing through O3 on the Voorpagina katern).
- **Recovery**: the Voorpagina workflow always goes through O2 → O3(Voorpagina), never the homepage.
- **Evidence**: `recon/edition-structure.md` §"Voorpagina concept"; `rules.md` R3.

---

## P6 — A website-only Section is accepted as a print katern

The website exposes Sections with no print counterpart (Den Haag, Boeken, Leven, Carrière). Accepting one as a mental-model Section violates invariant S1 and confuses the reader's print expectation.

- **Detection signal**: `UNKNOWN_KATEREN_NAME` — the caller-supplied Section name is not in the eleven print katernen.
- **Typed error**: `ArgumentError` (`nrc.argument`).
- **Recovery**: suggest the nearest print katernen; never silently substitute a website section.
- **Evidence**: `recon/edition-structure.md` §"The two taxonomies" (mismatches); `rules.md` R2; `aggregates.md` Section invariant S1.

---

## P7 — Sport has no website index but is a valid katern

Sport is a print katern with no website Section index. A reader asking for "het sport-katern" must be served from the Edition data (O2/O3), not a website index that does not exist. Treating "no website index" as "no Section" would wrongly deny the reader the Sport katern.

- **Detection signal**: `SECTION_HAS_NO_WEBSITE_INDEX_BUT_EXISTS_IN_EDITION` — O2 lists the katern (e.g. Sport) with Articles, even though no website index exists for it.
- **Typed error**: none — the operation succeeds via O2/O3; the pitfall is *avoiding* a false `NotFoundError`.
- **Recovery**: n/a (the Edition data is the source of truth; the website index is not consulted for katern membership).
- **Evidence**: `recon/edition-structure.md` §"The two taxonomies" (Sport mismatch); `recon/rating.md` gap 5.

---

## P8 — An empty Section is mistaken for a missing Section

A katern that exists but holds no Articles today (e.g. `Wetenschap` on a bare day) must return `EmptyResultError`, not `NotFoundError`, and never a silent empty list. Confusing the two either errors when it should not, or returns success-with-nothing when it should report "bare today."

- **Detection signal**: `EMPTY_SECTION_RETURNED_AS_SUCCESS` — O3 returns an empty Article list without raising `EmptyResultError`, or raises `NotFoundError` for a katern that O2 lists as present. (A forbid-list check in F6.)
- **Typed error**: `EmptyResultError` (`nrc.empty_result`) — the correct behaviour; the pitfall is the *absence* of this raise.
- **Recovery**: n/a (prevented by construction); the forbid-list test asserts the raise.
- **Evidence**: `recon/edition-structure.md` §"Print katernen"; `rules.md` R6; `aggregates.md` Section invariant S2.

---

## P9 — No Body and no Luister-versie on a text-bearing Article

If both O4 and O5 fail on an Article the krant data marks as text-bearing (`article_type ≠ illustratie`), the module must not return a silent empty Body. This is the headline silent-failure trap for a hybrid text/audio provider.

- **Detection signal**: `NO_BODY_AND_NO_AUDIO_ON_TEXT_ARTICLE` — the krant `article_type ≠ illustratie`, but O4's Body container is empty/truncated and O5 returned no audio address.
- **Typed error**: `DriftError` (`nrc.drift`) → health `suspect`.
- **Recovery**: report "dit artikel kan ik niet voorlezen"; never return an empty Body as success (invariant A3).
- **Evidence**: `recon/content-delivery.md` §"Full body available authenticated" and §"Pre-recorded TTS audio"; `aggregates.md` Article invariant A3.

---

## Verify gate
Each pitfall has a named detection signal (the `DETECTION_SIGNAL` / named condition above). ✓
