# C2 — Aggregates & Value Objects

The mental model is expressed in print vocabulary (see `ubiquitous-language.md`). Each aggregate below has an explicit **identity** field and at least one **invariant** — a rule that, if broken, means the object is not a valid instance of its type.

---

## Aggregate: Edition

The unit the End User thinks of as "the paper of a given day."

| Aspect | Value |
|---|---|
| **Identity** | `(Title, edition date)` — e.g. `(NRC, 2026-06-22)`. |
| Contains | An ordered list of **Sections** (katernen). |
| Lifecycle | Immutable once published; an Edition is never re-edited, though its Articles may receive **Correcties** (those evolve the Article, not the Edition). |

**Invariants**

1. *Edition date is a real publication date.* An Edition exists only for a date on which the Title was actually published. A date with no issue is not an empty Edition — it is *no Edition at all* (the `list editions` operation simply omits it). Breaking this invariant yields `NotFoundError` (`nrc.not_found`).
2. *An Edition has at least one Section.* A published Edition always carries at minimum the Voorpagina. An Edition-detail response with zero Sections is a `DriftError` (`nrc.drift`) — the contract broke, not the newspaper.
3. *Section ordering is stable within an Edition.* The katernen appear in a fixed print order (Voorpagina first, … , Cultuur last). The module may rely on this order; an out-of-order or duplicated Section name is a `DriftError`.

*Evidence: `recon/edition-structure.md` §"Edition concept", §"Print katernen"; `recon/api.md` §1.*

---

## Aggregate: Section (Katern)

A named division of an Edition, holding an ordered list of Articles.

| Aspect | Value |
|---|---|
| **Identity** | `(Edition, katern name)` — e.g. `(NRC 2026-06-22, Binnenland)`. |
| Contains | An ordered list of **Articles**. |
| Lifecycle | Fixed at Edition publication; Articles may be Corrected but do not move between Sections after publication. |

**Invariants**

1. *A Section's name is drawn from the print katernen vocabulary.* Names not in the print taxonomy (e.g. the website-only `Den Haag`, `Boeken`, `Leven`, `Carrière`) are not Sections of this mental model — they are website conveniences. An unknown Section name supplied by a caller yields `ArgumentError` (`nrc.argument`).
2. *A Section may hold zero Articles and still be a valid Section.* An empty Section (e.g. `Wetenschap` on a day with no science filing) is a legitimate `EmptyResultError` (`nrc.empty_result`), not a `NotFoundError` — the Section exists, it is simply bare today.
3. *Commerciële Uiting is a Section but is never read aloud.* The module skips it when surfacing Articles for reading; it is listed for completeness only.

*Evidence: `recon/edition-structure.md` §"Print katernen", §"The two taxonomies" (mismatches).*

---

## Aggregate: Article

A single piece of journalism.

| Aspect | Value |
|---|---|
| **Identity** | The **Article identifier** — `a` + digits (e.g. `a4930367`). Stable across Correcties, headline changes, and address changes. |
| Belongs to | Exactly one **Section** (its `articleSection`). |
| Lifecycle | Published once; may receive Correcties that update Headline, Body, and `dateModified` without changing the identifier. |

**Invariants**

1. *An Article belongs to exactly one Section.* The `articleSection` tag is authoritative; the website index that surfaced the Article is not. An Article whose `articleSection` is absent or empty is a `DriftError` — the metadata contract broke.
2. *The Article identifier is immutable.* A Correctie changes the Headline and Body, never the identifier. Two fetches of the same identifier that return different identifiers indicate a contract break (`DriftError`).
3. *Every text-bearing Article has either a Body or a Luister-versie (or both).* An Article flagged as text-bearing (krant `article_type ≠ illustratie`) that yields neither Body nor Luister-versie is a `DriftError`, not a silent empty result.
4. *The Body is subscriber-gated; the Luister-versie is not.* Fetching the Body without a valid subscriber session yields `AuthError` (`nrc.auth`); fetching the Luister-versie does not.

*Evidence: `recon/edition-structure.md` §"Article identity", §"Section tag on articles"; `recon/content-delivery.md` §"Full body available authenticated", §"Pre-recorded TTS audio" (auth boundary).*

---

## Value Objects

Value objects have no identity of their own; they are defined entirely by their attributes.

### Article identifier
The stable `a<digits>` token. Equality is string equality. *Evidence: `recon/edition-structure.md` §"Article identity".*

### Byline
An ordered list of **Auteurs**. Each Auteur is a value object: `(name, author address)`. Equality is by the full list. *Evidence: `recon/edition-structure.md` §"Byline / author".*

### Kicker
A short topic label (one of the Article's `keywords`). Optional. May be empty. Equality by string.

### Lead
The standfirst text (JSON-LD `description`). Optional. A spoken-introduction candidate.

### Luister-versie
A pre-recorded spoken rendering of an Article, defined by: `(audio address, duration in seconds)`. Optional — present for ~92% of text-bearing Articles, absent for illustrations. *Evidence: `recon/content-delivery.md` §"Pre-recorded TTS audio".*

### Timestamps
A triple `(dateCreated, datePublished, dateModified)`, each ISO 8601 UTC. `dateModified` advances on each Correctie. Equality by the triple. *Evidence: `recon/content-delivery.md` §"Article metadata".*

---

## Aggregate boundaries (what is *not* an aggregate)

- The **website homepage** is not an aggregate — it is a continuous-news stream with no print counterpart. It is never an operation target.
- The **website-only sections** (Den Haag, Boeken, Leven, Carrière) are not aggregates — they have no print katern. They may appear in search results but are not first-class Sections of the mental model.
- The **session cookie** and **login handshake** are transport concerns, not domain concepts — they live in `spec/` only.
