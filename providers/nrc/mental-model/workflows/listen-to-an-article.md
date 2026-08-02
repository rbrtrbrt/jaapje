# Workflow — Listen to an Article

**End User intent**: "Lees dit artikel voor" / "Speel de luister-versie" — get the spoken rendering of one Article, preferring NRC's own narration over Gemini TTS.

This is the audio-first workflow made possible by the B4 finding (pre-recorded spoken editions). It embodies the decision that NRC is a **hybrid text/audio provider**: the Luister-versie is tried first because it is public, zero-latency, and professionally narrated; the Body is the fallback.

## Steps

### Step 1 — Resolve the Article identifier

- **pre**: the caller named an Article (by identifier, or by a Headline/address that the Agent resolves to an identifier).
- **do**: normalise to an `a<digits>` Article identifier. If the input is a Headline or address, the identifier is the stable suffix; if it cannot be resolved, raise `ArgumentError`.
- **post**: a valid Article identifier is in hand.
- **fail**: `ArgumentError` (`nrc.argument`) — input is not a valid identifier and cannot be resolved to one.
- **recover**: prompt the reader to name the Article again, or offer to search (workflow `find-by-topic.md`).
- **evidence**: `recon/edition-structure.md` §"Article identity" — the `a<numeric>` suffix is the stable identity, present in every Article address.

### Step 2 — Try the Luister-versie first

- **pre**: a valid Article identifier.
- **do**: call **O5 (Get Luister-versie)**. If it returns a value object, hand the audio address and duration to AudioHAL for immediate playback (the MP3 is public and seekable).
- **post**: the Luister-versie is playing.
- **fail**: `EmptyResultError` (`nrc.empty_result`) — no Luister-versie for this Article (~8% of text-bearing Articles, plus all illustrations); `NotFoundError` (Article gone); `DriftError` (audio player element missing where the krant data says audio exists).
- **recover**: on `EmptyResultError`, fall through to Step 3 (Body + Gemini TTS). On `DriftError`, fall through to Step 3 and flag health `suspect`.
- **evidence**: `recon/content-delivery.md` §"Pre-recorded TTS audio" — public MP3, seekable (HTTP Range), 92% coverage; `recon/selectors.md` §2 — the audio player element carries `src` and `duration`.

### Step 3 — Fall back to the Body + Gemini TTS

- **pre**: O5 returned `EmptyResultError` (no Luister-versie).
- **do**: call **O4 (Get Body)**; feed the Body paragraphs to Gemini TTS for synthesis.
- **post**: the Body is being synthesised and played.
- **fail**: `AuthError` (no valid subscriber session for the Body) / `NotFoundError` / `DriftError` (no Body on a text-bearing Article).
- **recover**: on `AuthError`, re-authenticate and retry O4 once; on `DriftError` with neither Body nor Luister-versie, report "dit artikel kan ik niet voorlezen" (do not return a silent empty Body — invariant A3).
- **evidence**: `recon/content-delivery.md` §"Full body available authenticated" (Body in the named content container, subscriber-gated); `recon/selectors.md` §1.

## Verify gate
Every `do` edge has a non-empty `evidence` pointer. ✓

## Note on the canonical verb set (for D1)
This workflow is the strongest argument for a `play`/`stream` verb in the canonical CLI contract: the Luister-versie yields a seekable audio address that AudioHAL consumes directly, distinct from `get` (which returns text for the Agent to synthesise). The decision is recorded for D1; the mental model itself simply names the Luister-versie as a first-class value object of the Article.
