# D1 — Canonical CLI Contract

> Historical contract for the removed verb-based binding. The rebuilt provider's CLI invokes the [seven-tool interface](tool-calling-api.md); see [current commands and configuration](../README.md).

This is the technical control file that maps the **print mental model** (Section C) to a concrete verb set and JSON output shapes. Unlike the mental-model files, this spec uses technical vocabulary freely — website mechanics live here, by design.

The **canonical verb set** is provider-agnostic: a provider exposes a *subset*. This file (a) defines the full canonical set, (b) records which subset NRC exposes and why, and (c) sketches the JSON output shape per verb — these shapes are the contract that the Provider Module (F) emits and the Provider Skill (G) examples must match byte-identical (modulo pattern-asserted fields).

---

## The canonical verb set (provider-agnostic)

| Verb | Returns | Consumed by | When a provider exposes it |
|---|---|---|---|
| `list` | An enumerable set of items at one level of the domain hierarchy | The Agent (to announce choices) | Always — the orientation verb |
| `get` | **Text** content for the Agent to read aloud via Gemini TTS | The Agent → Gemini TTS | When the provider has text content |
| `play` | A **native audio** rendering, downloaded to SSD with progressive playback (AudioHAL plays the local file) | AudioHAL (direct playback, no TTS) | When the provider offers pre-recorded audio |
| `search` | A list of matches by keyword | The Agent (to announce/choose) | When the provider has a query surface |
| `download` | A media **file** saved to SSD (seekable, offline) without immediate playback | AudioHAL (offline playback) | When the artifact IS media and pre-fetch without playback is wanted |
| `stream` | A **live** media stream (buffered to SSD for pause/seek) | AudioHAL (live playback) | When the provider is a live broadcast |

### Resolving the open question: `play` vs `download` vs `stream`

The spike's plan assumed NRC was a pure text provider (`list`/`get`/`search`, no media verbs). Recon (B4) discovered pre-recorded spoken-word audio (the Luister-versie). This reopens the verb question. The resolution:

- **`download`** does not apply — the Luister-versie is a per-article MP3, not a book-length artifact to own offline. (It applies to audiobook providers like #2.)
- **`download`** as a standalone verb does not apply — the Luister-versie's download is the *strategy* behind `play` (progressive download-to-SSD with early playback), not a separate user action. The Integrator decided this in D2/5. (Standalone `download` for pre-fetching without playback is a possible future enhancement.)
- **`stream`** does not apply — the Luister-versie is not a live broadcast, and the progressive-download strategy persists the full file to SSD (unlike a live stream). (It applies to radio providers.)
- **`play`** applies — the Luister-versie is a native audio rendering of a single Article, downloaded to SSD with progressive playback, consumed by AudioHAL from the local file, distinct from `get` (which returns text for the Agent to synthesise).

The distinction between `get` and `play` is the crux:

| | `get article` | `play article` |
|---|---|---|
| Returns | Body text (paragraphs) | Local SSD audio path (progressive download) |
| Read by | Gemini TTS (synthesised) | AudioHAL (native recording from local file) |
| Auth | Subscriber session required (Body is gated) | None on the MP3 (public); cookie needed to discover the URL |
| Latency | TTS synthesis per article | Progressive — playback starts before download completes; instant on cache hit |
| Persistence | Not persisted (text is re-synthesised each time) | MP3 cached to SSD for offline replay |
| Fallback | (none — this is the fallback) | Falls back to `get` when no audio exists |

This resolves the spike's open question: **the canonical contract gains a `play` verb for providers with a native audio modality; `play`'s default strategy is progressive download-to-SSD (robust playback, offline replay, cache hits) rather than network streaming. `download`/`stream` remain as standalone verbs for media-artifact and live-broadcast providers respectively.** A provider exposes the subset its content supports.

---

## NRC's exposed subset

NRC exposes **four** of the six canonical verbs:

| Verb | Exposed? | NRC mapping |
|---|---|---|
| `list` | ✅ | List Editions; list Sections of an Edition; list Articles in a Section |
| `get` | ✅ | Get an Article's Body (text → Gemini TTS) |
| `play` | ✅ | Get an Article's Luister-versie (progressive download-to-SSD → AudioHAL plays local file) |
| `search` | ✅ | Search Articles by keyword |
| `download` (standalone) | ❌ | Download is the strategy behind `play`, not a separate verb (see D2 Decision 5) |
| `stream` | ❌ | NRC is not a live broadcast |

---

## Verb signatures & JSON output shapes

Each signature names its arguments in **print vocabulary** (from `mental-model/ubiquitous-language.md`). The JSON shapes sketch the module's output envelope (the full envelope is finalised in F1; here we fix the *content shape* per verb).

### `list` — three levels

The `list` verb is overloaded by a `what` argument selecting the hierarchy level. This keeps the verb set small while covering O1–O3.

#### `list editions`

```
list(what=editions, title="NRC"?, limit=10?)
```

```json
{
  "editions": [
    {
      "title": "NRC",
      "edition_date": "2026-06-22",
      "display_title": "maandag, 22 juni 2026",
      "frontpage_image": "https://images.nrc.nl/.../101-medium-12fee5.jpg"
    }
  ]
}
```

- Maps to **O1** (`operations.md`).
- Source: `GET /de/data/NH/` — Public API, no auth (`recon/api.md` §1).

#### `list sections`

```
list(what=sections, edition_date="2026-06-22", title="NRC"?)
```

```json
{
  "edition": { "title": "NRC", "edition_date": "2026-06-22" },
  "sections": [
    { "name": "Voorpagina", "order": 1, "article_count": 5 },
    { "name": "Binnenland", "order": 3, "article_count": 8 }
  ]
}
```

- Maps to **O2** (the Section list portion).
- `Commerciële Uiting` is returned but flagged `non_editorial: true` (R7 — never read aloud).
- Source: `GET /de/data/NH/YYYY/MM/DD/` — Public API (`recon/api.md` §1).

#### `list articles`

```
list(what=articles, edition_date="2026-06-22", section="Binnenland", title="NRC"?)
```

```json
{
  "edition": { "title": "NRC", "edition_date": "2026-06-22" },
  "section": "Binnenland",
  "articles": [
    {
      "id": "a4930367",
      "headline": "Het belangrijkste nieuws van…",
      "kicker": "Oekraïne",
      "byline": [{"name": "Steven Derix", "url": "/auteur/steven-derix/"}],
      "published_at": "2026-06-21T09:32:27+00:00",
      "has_audio": true
    }
  ]
}
```

- Maps to **O3**.
- `has_audio` is a boolean hint from the krant data (`article_type ≠ illustratie`) so the Agent can prefer `play` over `get`.
- Empty list → `EmptyResultError` (R6), not a silent success.
- Source: derived from O2's Edition data — no separate fetch (`recon/api.md` §1).

### `get` — Article Body (text)

```
get(article_id="a4930367", what=body)
```

```json
{
  "article": {
    "id": "a4930367",
    "headline": "Het belangrijkste nieuws van…",
    "lead": "Terugvallen op een handboek kon Robert Brovdi niet…",
    "byline": [{"name": "Steven Derix"}],
    "section": "buitenland",
    "kicker": "Oekraïne",
    "published_at": "2026-06-21T09:32:27+00:00",
    "modified_at": "2026-06-22T07:33:03+00:00"
  },
  "body": [
    "Terugvallen op een handboek kon Robert Brovdi niet…",
    "Het tweede probleem was…"
  ]
}
```

- Maps to **O4**.
- `body` is an ordered array of paragraph strings — directly suitable as Gemini TTS input (`recon/content-delivery.md` §"Body-to-speech suitability").
- Auth: subscriber session required (`AuthError` without — P1).
- Source: `GET /nieuws/...` + `.googlebot-article-content p` — UI/DOM visible-UI contract, named in JSON-LD (`recon/api.md` §4, `recon/selectors.md` §1).

### `play` — Article Luister-versie (progressive download-to-SSD)

```
play(article_id="a4930367")
```

```json
{
  "article": { "id": "a4930367", "headline": "Het belangrijkste nieuws van…" },
  "audio": {
    "source_url": "https://static.nrc.nl/tts/4930367-20260622-073333.mp3",
    "local_path": "/home/jaapje/cache/nrc/a4930367.mp3",
    "duration_seconds": 676,
    "format": "mp3",
    "download_status": "downloading",
    "playable": true
  }
}
```

- Maps to **O5**.
- **Strategy (per Integrator decision D2/5)**: the module downloads the MP3 to a deterministic SSD path (`/home/jaapje/cache/nrc/<article_id>.mp3`). Playback starts as soon as enough is buffered — AudioHAL reads from the *local file*, not the network. The download continues in the background; once complete, the full file is on SSD for offline replay and instant seek.
- **Cache behaviour**: a subsequent `play` for the same article checks the SSD path first. If the file exists and is complete, playback starts instantly from disk (no network). If partial, the download resumes.
- `download_status` is one of: `downloading` (playback can start, download ongoing), `complete` (full file on SSD), `cached` (played from existing SSD file, no network).
- `playable: true` means AudioHAL can begin immediately (enough buffered or fully cached). `playable: false` would mean the download hasn't buffered enough yet — the module waits before returning.
- Auth: none on the MP3 itself, but the article HTML must be fetched (cookie-gated) to discover the source URL.
- Absent audio (no Luister-versie for this article) → `EmptyResultError` (the documented fallback trigger to `get`).
- Source: `GET /nieuws/...` + `dmt-audioplayer[src]` for URL discovery; `GET static.nrc.nl/tts/...` for the MP3 download — Public API (`recon/api.md` §4, `recon/selectors.md` §2, `recon/content-delivery.md` §"Pre-recorded TTS audio").

### `search` — keyword query

```
search(query="drone", limit=10?)
```

```json
{
  "query": "drone",
  "total": 42,
  "results": [
    {
      "id": "a4930123",
      "headline": "Dreigement van boven…",
      "byline": [{"name": "…"}],
      "published_at": "2026-06-20T…",
      "section": "buitenland"
    }
  ]
}
```

- Maps to **O6**.
- Auth: subscriber session required (cookie-auth API).
- Zero matches → `EmptyResultError` (legitimate empty answer).
- Source: `GET /nrseek/search/keyword?query=` — Cookie-authenticated API (`recon/api.md` §2).

---

## Error envelope (shape)

All verbs return errors as a typed envelope (the full vocabulary is in `RULES.md` §"Exception Hierarchy"):

```json
{
  "error": {
    "code": "nrc.auth",
    "message": "Subscriber session required to read this article's body.",
    "retry": "reauthenticate"
  }
}
```

The `code` is one of the eight `nrc.<category>` strings from `RULES.md`. The `retry` field names the documented recovery (e.g. `reauthenticate`, `fallback_to_get`, `none`). This shape is fixed here; the Python exception classes are defined in F1.

---

## Verify gate

Each verb has an NRC mapping + a JSON output shape sketch:
- `list` (3 levels) → O1/O2/O3, shapes above ✓
- `get` → O4, shape above ✓
- `play` → O5 (progressive download-to-SSD), shape above ✓
- `search` → O6, shape above ✓
- `download` (standalone) / `stream` → documented as not applicable to NRC ✓

The `play` vs `download` vs `stream` open question is resolved: `play` added for native audio modality with progressive download-to-SSD as the default strategy (Integrator decision D2/5); `download`/`stream` remain as standalone verbs for media-artifact/live-broadcast providers.
