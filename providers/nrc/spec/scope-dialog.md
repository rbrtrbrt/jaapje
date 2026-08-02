# D2 — Integrator Scope-Design Dialog (recorded)

This records the Integrator's decisions on which operations the NRC Provider Module exposes in **v1**, constrained to the canonical verb set from D1. The dialog was conducted as an interview: the Agent presented each scope question with options and reasoning, and the Integrator chose. Decisions are recorded below with the reasoning that was presented at decision time.

The Integrator's framing question for each verb: *does exposing this verb in v1 advance the spike's thesis (the recon→spec→skill loop on a print-centered mental model), or does it add surface without testing the thesis?*

---

## Decision 1 — `list`: IN SCOPE (v1), all three levels

**Verb**: `list` (editions, sections, articles — all three levels)
**Integrator's choice**: ship all three levels in v1.
**Reasoning presented**: all three levels are needed to walk the Edition → Section → Article hierarchy that the print mental model is built on. `list editions` lets the Agent say "here are recent papers" and handles the morning-before-publication edge case; `list sections` announces the katernen; `list articles` surfaces a katern's contents. All three use the public krant data API (the most stable contract, rung 1).
**Tied to**: D1 `list editions` / `list sections` / `list articles`; operations O1/O2/O3.

---

## Decision 2 — `get`: IN SCOPE (v1)

**Verb**: `get` (Article Body, text → Gemini TTS)
**Integrator's choice**: ship in v1.
**Reasoning presented**: `get` is the fallback read path — when no Luister-versie exists (~8% of text-bearing Articles plus all illustrations), the Body is synthesised via Gemini TTS. It is also the verb that exercises the paywall (the subscriber-gated Body), the binding's central auth concern. Shipping `get` without `play` would still yield a working newspaper reader; shipping `play` without `get` would leave an 8% gap with no fallback. Both must ship together for a complete read path.
**Tied to**: D1 `get`; operation O4.

---

## Decision 3 — `play`: IN SCOPE (v1)

**Verb**: `play` (Article Luister-versie, native audio → AudioHAL)
**Integrator's choice**: ship in v1.
**Reasoning presented**: `play` is the verb that the B4 recon finding *created*. Deferring it to v1.1 would hide the spike's most interesting result — that the loop accommodated a mid-spike discovery (NRC is hybrid text/audio, not pure text). The `listen-to-an-article` workflow (C5) depends on `play` as the primary path with `get` as fallback. Shipping `play` in v1 is what tests whether the canonical contract (D1) and the mental model (C) correctly absorbed a second content modality. Its inclusion *is* a thesis test. Without `play`, 92% of articles fall back to slower, lower-quality TTS synthesis unnecessarily.
**Tied to**: D1 `play`; operation O5.

---

## Decision 4 — `search`: IN SCOPE (v1)

**Verb**: `search` (keyword query across the archive)
**Integrator's choice**: ship in v1.
**Reasoning presented to the Integrator** (the case for deferring, which the Integrator weighed and overrode): `search` maps to no concept in the print mental model — a printed edition has no "search," it has a Voorpagina, katernen, and an archive. It tests "can we query a database," not "can we model a newspaper." Deferring would keep v1 focused on the print-model thesis and shrink the v1 drift surface.
**Integrator's override**: ship `search` in v1. It is fully recon-verified (High confidence, cookie-authenticated API at rung 2) and the workflow (`find-by-topic.md`) is already written. The Integrator judged that a v1 binding that omits search is less useful to the End User, and that the print-model thesis is already well-exercised by `list`/`get`/`play` — `search` adds a real affordance without undermining the thesis. The drift surface is accepted.
**Consequence**: F4 (search implementation) is in scope for v1. The v1 canary (H2) guards the search endpoint alongside the others.
**Tied to**: D1 `search`; operation O6.

---

## Decision 5 — `download` / `stream`: OUT OF SCOPE as standalone verbs; `play` uses progressive download-to-SSD

**Verbs**: `download`, `stream`
**Integrator's choice**: neither `download` nor `stream` is exposed as a standalone verb. However, the Integrator directed that `play`'s implementation strategy is **download-to-SSD with progressive playback** (playback starts before the download completes), not network streaming.

**Reasoning presented**: the Luister-versie MP3 is ~8MB per article, public (no auth), seekable. Two strategies were offered: (a) stream the URL directly to AudioHAL via HTTP Range, or (b) download to SSD first, then play from disk. The Integrator chose download-to-disk for robustness (network drops don't interrupt playback, offline replay is possible, seek is instant once cached) — and added that playback should start before the download finishes (progressive download).

**How this maps to verbs**:
- `download` as a standalone verb is **not applicable** — the download is the *strategy* behind `play`, not a separate user-facing action. The End User says "play this article"; the module downloads-to-SSD-with-progressive-playback behind the scenes. (A standalone `download` verb for pre-fetching without playback is a possible future enhancement, not in v1.)
- `stream` is **not applicable** — NRC is not a live broadcast. The progressive-download strategy is not "streaming" in the canonical sense (it persists the full file to SSD; a live stream does not).
- `play` is redefined in D1: instead of handing a network URL to AudioHAL, the module downloads the MP3 to a known SSD path and hands the *local path* to AudioHAL once enough is buffered. The file persists for offline replay; subsequent `play` calls for the same article hit the SSD cache.

**Consequence for D1**: the `play` verb's output shape and implementation strategy change (see D1 §`play`). The `get`-vs-`play` distinction holds: `get` returns text for Gemini TTS synthesis; `play` returns a local audio file path (progressively downloaded). AudioHAL reads from the local file, not the network.

**Tied to**: D1 `play` (redefined), `download`/`stream` (rows marked ❌ as standalone verbs); operation O5.


---

## v1 scope summary

| Verb | v1 | v1.1 | Never |
|---|---|---|---|
| `list` (3 levels) | ✅ | | |
| `get` | ✅ | | |
| `play` (progressive download-to-SSD) | ✅ | | |
| `search` | ✅ | | |
| `download` (standalone) | | | ❌ |
| `stream` | | | ❌ |

**v1 ships four verbs** (`list`, `get`, `play`, `search`) covering all four workflows: `read-todays-paper`, `read-a-section`, `listen-to-an-article`, and `find-by-topic`. `play` downloads the Luister-versie MP3 to SSD with progressive playback (playback starts before download completes); the file persists for offline replay. No workflow waits for v1.1.

---

## Verify gate

Dialog recorded as decisions, each tied to a verb from D1:
- Decision 1 → `list` ✓
- Decision 2 → `get` ✓
- Decision 3 → `play` ✓
- Decision 4 → `search` ✓
- Decision 5 → `download` / `stream` (not standalone; `play` redefined to progressive download-to-SSD) ✓

Each decision states the Integrator's choice + the reasoning presented; the v1 scope is summarised as a verb-by-verb table.
