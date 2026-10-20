# NRC reading-module rules

Current implementation: [provider README](README.md), [seven-tool contract](spec/tool-calling-api.md), and `module/`. Older binding/CLI specs and operational notes are historical; their `NRCClient` and exception subclasses were removed during the clean rebuild.

## Results and failures

Tools return an unwrapped result object with `status` (`ready`, `partial`, `accepted`, `needs_clarification`, `confirmation_required`, `unavailable`). Missing capabilities, confirmed absent editions, legitimate empty selections and required clarification are not network errors. Slow discovery/preparation returns a job ID; it is not proof of playback.

Internally `NRCError(code, message, retry, reason)` carries sanitized failures; `Unavailable(reason, **details)` carries valid capability/resource outcomes. CLI/voice results never return credentials, authentication cookies or private filesystem paths.

```json
{"error":{"code":"nrc.access","message":"NRC denied access.","retry":"none","reason":"entitlement_denied"}}
```

| Code | Meaning | Recovery advice |
| --- | --- | --- |
| `nrc.argument` | Invalid schema/action/field combination; validate before side effects | `none` |
| `nrc.auth` | Missing/rejected NRC session or unsuccessful login | `reauthenticate` |
| `nrc.access` | Source entitlement denied or unknown independently of login | `none` |
| `nrc.not_found` | NRC resource returned not found; not proof of a non-publication day | `none` |
| `nrc.network` | Connection/timeout or incomplete transfer | `retry` |
| `nrc.server` | Unexpected provider HTTP response | `backoff` |
| `nrc.rate_limit` | NRC HTTP 429 or too many pending local jobs | `backoff` |
| `nrc.drift` | Unknown response shape, content type, selector, canonical identity or redirect contract | `recon` |
| `nrc.synthesis` | Exact Gemini narration failed | reason-specific; never automatic paid retry |
| `nrc.storage` | Local validation, persistence, permissions, disk or decoder prerequisite failure | `none` |
| `nrc.playback` | Local decoder or audio output failed | `none` |
| `nrc.error` | Unexpected sanitized implementation failure; retains exception type, not remote error text | `none` |

`nrc.synthesis` includes `source: gemini` and exact `model: gemini-3.8-flash-tts`. Reasons distinguish `key_missing`, `key_rejected`, `quota`, `model_unavailable`, `network`, `incomplete_output`, and `generation_failed`. No key, request headers or token-bearing source URLs appear in failure messages. Recovery advice is information, not permission to switch models or incur another synthesis charge.

Mutating failures include `operation_id` and `operation_committed` (`true`, `false`, or `null` for uncertain persistence). Retain job/artifact IDs for committed work and reconcile uncertain outcomes through status/history before retry. Cancellation does not delete already-published artifacts. Terminal job records retain bounded invocation/result context; completed-job events are separate host updates, never duplicate FunctionResponses.

## Access and retrieval

- Credential flow: actual NRC CAS form, including hidden execution/service fields, followed by independent `/login-status` verification. Private session cache is reusable; a cached edition is not a fresh authentication check.
- Article entitlement: NRC's own Zephr decision, separately from session permissions. SSR length, premium flags, HTTP 200 and audio-widget presence do not authorize full text or a new native-audio download.
- Caller targets are article IDs/module-issued references/typed edition queries, never arbitrary URLs. Remote source links and every redirect are validated against exact NRC hosts. Credentials are submitted only to the observed login host; cross-host credential-preserving redirects are rejected.
- NRC request starts are serialized at least two seconds apart, including redirects. The courteous wait is asynchronous. There is no automatic source/model broadening.
- Missing dated edition requires a successfully parsed authoritative index covering that date, or an explicit source absence. A failed day request is not absence evidence.
- Edition membership comes from edition JSON, not article publication date or website category. Section names are edition-local. Counts deduplicate supported editorial article identities; report excluded service/ad/game/image-only material.
- Ordered extraction preserves inline spacing, headings and list items. Captions remain explicitly classified for optional narration profiles; promotions/related navigation are excluded. Historical editions may retrieve current online versions; report that provenance.

## Local audio and state

- New native downloads require granted article access. Playback consumes a completed validated local artifact, never a remote URL.
- Full decoding, media/container/duration checks, atomic private publication and exact source/content/configuration identity precede offline readiness. Cache lookups reject missing/changed files; refreshed copies preserve old/in-use versions.
- Gemini uses authorized complete text, deterministic profiles/chunks and exact `gemini-3.8-flash-tts`. NRC is default; Gemini/fallback requires explicit selection. Native download/network/authentication failure is not permission for synthesis fallback.
- The local player feeds bounded PCM through HAL, with pitch-preserving speed. Pause/seek clear queued article PCM and fence stale decoder writes. Position accuracy is explicitly approximate; native paragraph alignment is unknown.
- Browse state, player/queue, artifacts/jobs and durable history/bookmarks are independent. Stable choice ordinals survive detours. Stop preserves queue; forgetting history preserves audio; deletion preserves in-use artifacts.
- Confirm destructive bulk scope before committing. A confirmation ID is scoped, expiring and single-use. Marking unheard/forgetting does not recreate progress from a merely paused item.
- Timers use monotonic wall time, including pauses. “Tomorrow continue” saves a plan; it does not schedule autonomous playback.

## Evidence and limits

[The implementation verification](README.md#verification) distinguishes actual source/Gemini/HAL smoke from hermetic tests and design examples. Unknown alignment, entitlement, metadata, archive coverage, pricing or fidelity must remain unknown rather than invented. No subjective hearing/quality guarantee, publisher API stability guarantee or distribution license is inferred from successful access.
