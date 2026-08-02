# NRC Provider — Single Source of Truth Rules

All other NRC binding artifacts (module, skill, specs) reference this file by section and never restate a rule with different wording.

## Exception Hierarchy

The Provider Module raises typed exceptions. Every operation (see `mental-model/operations.md`) maps its error scenarios to one of these. The mental-model and skill files reference these by name; only the module (F1) defines their Python classes.

| Exception | Code string | Raised when |
|---|---|---|
| `AuthError` | `nrc.auth` | The cached session cookie is absent, expired, or rejected (paywall-deny on a subscriber article, `login-status` returns `{}`). Re-authentication is the recovery. |
| `ArgumentError` | `nrc.argument` | A caller-supplied value is invalid before any network call (malformed edition date, unknown section name, unparseable article identifier). No provider state is touched. |
| `NotFoundError` | `nrc.not_found` | The named entity exists in the mental model's vocabulary but no matching edition/section/article was published (e.g. no edition on a requested date, article identifier not in the archive). Distinguished from `EmptyResultError`. |
| `EmptyResultError` | `nrc.empty_result` | The operation completed but yielded no items (e.g. a section that exists but holds no articles in a given edition, a search query with zero hits). Not a failure of the request — a legitimate empty answer. |
| `RateLimitError` | `nrc.rate_limit` | The self-imposed courtesy limit was hit (see §Transport Selection). The module raises this *before* the server would, per the "don't get banned by discovery" rule. Never observed from NRC in recon. |
| `NetworkError` | `nrc.network` | Transport failure with no provider response (DNS, connection refused, TLS, timeout). Retryable. |
| `ServerError` | `nrc.server` | NRC returned an HTTP 5xx or an unexpected non-2xx that is not auth/not-found/rate-limit. Retryable after backoff. |
| `DriftError` | `nrc.drift` | A response arrived but its shape broke a documented contract (selector missing, JSON-LD absent where always present, unexpected content-type). Triggers health write-back to `suspect`. |

## JSON Envelope

Every operation returns either a **success shape** (verb-specific, defined in `spec/cli-contract.md`) or an **error envelope**. The module raises typed exceptions internally; a wrapper (the CLI entrypoint, or the ToolRegistry integration) converts exceptions to the error envelope.

### Success shape

The verb-specific JSON object from `spec/cli-contract.md` (e.g. `{"editions": [...]}`, `{"article": {...}, "body": [...]}`). No wrapping — the shape IS the envelope on success.

### Error envelope

```json
{
  "error": {
    "code": "nrc.<category>",
    "message": "Human-readable description of what went wrong.",
    "retry": "<strategy>"
  }
}
```

The `retry` field names the documented recovery strategy, one of:

| `retry` value | When | Source |
|---|---|---|
| `reauthenticate` | `AuthError` — session expired/invalid | `mental-model/operations.md` O4/O6 |
| `fallback_to_get` | `EmptyResultError` on `play` (no Luister-versie) | `mental-model/workflows/listen-to-an-article.md` |
| `none` | `ArgumentError`, `NotFoundError` — no retry helps | `mental-model/operations.md` |
| `retry` | `NetworkError` — transient transport failure | `mental-model/operations.md` O1 |
| `backoff` | `ServerError`, `RateLimitError` — retry after delay | `RULES.md` §Transport Selection |
| `recon` | `DriftError` — contract broke; needs re-recon, not retry | `RULES.md` §Drift Detection |

## Error Code Vocabulary

See the **Code string** column of the Exception Hierarchy above. Codes are namespaced `nrc.<category>`, lowercase, dot-separated. The skill and spec reference codes by this string, never by Python class name.

## Transport Selection

- **Rung**: plain HTTP via `curl_cffi` (browser-impersonation TLS profile, no headless browser).
- **Rationale**: NRC does not resist automation (no CAPTCHA, no Cloudflare managed challenge — `recon/rating.md`). Article bodies are server-rendered in the initial HTML (`recon/content-delivery.md`), so no XHR/hydration replay is needed.
- **Rate limit**: self-imposed at **1 request per 2 seconds** (conservative courtesy; NRC publishes no numeric limit — `recon/tos.md`). The module enforces this client-side and raises `RateLimitError` before exceeding it.

## Naming Conventions

- Edition identity: ISO date `YYYY-MM-DD` + title (default `NRC`).
- Article identity: the `a<numeric>` suffix (e.g. `a4930367`) — the stable identifier that survives slug/correction changes. The human-readable slug is display-only.
- Section identity: the print katern name (e.g. `Binnenland`, `Sport`). The mental model follows the print katernen, not the website navigation.
- Mental-model files use **print vocabulary only** (Dutch newspaper terms). Web jargon (`page`, `route`, `card`, `endpoint`, `slug`) appears only in `spec/` and `recon/`, never in `mental-model/`.

## Drift Detection

- **Drift signals** (any one flips health to `suspect`): the body selector `.googlebot-article-content` is absent on an article that JSON-LD marks as text-bearing; JSON-LD `<script>` block is absent on an article; the krant data API returns a non-JSON content-type; the `dmt-audioplayer[src]` selector is absent on >15% of articles where the krant API reports `article_type ≠ illustratie`.
- **Health states**: `healthy` (default), `suspect` (a drift signal fired; module follows its C5 fallback path), `broken` (a core operation — edition listing or article fetch — fails outright).
- **Write-back**: health is written to the device-local overlay (E5), never edited into this seed file. Promotion from overlay → seed happens via re-recon.
