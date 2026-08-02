# C1 — Ubiquitous Language

The End User's mental model of NRC is the **printed edition**. Every term below comes from the world of newsprint, not from the website. The website is one rendering of these concepts; the technical binding (in `spec/`) is where website mechanics appear — never here.

> Verify gate: a search for the spike's banned web-jargon terms yields zero hits in this file. Where a physical leaf of the paper is meant, the Dutch word **pagina** is used (print vocabulary), never the English web term.

---

## Title

A **Title** is a distinct newspaper brand published under the NRC umbrella. The binding's default Title is **NRC**. The archive also carries historical Titles — `nrc.next`, `NRC ochtend`, `Algemeen Handelsblad`, `Nieuwe Rotterdamsche Courant` — the latter two merged into NRC in 1970 and exist only as back issues.

A Title plus a date uniquely identify an Edition.

*Evidence: `recon/edition-structure.md` §"Multiple titles".*

## Edition

An **Edition** is a single dated issue of a Title. Its identity is the pair *(Title, edition date)*. An Edition is the unit the End User thinks of as "today's paper" or "the paper of 22 June 2026."

The edition date is the date printed on the masthead, **not** the moment an article was filed. Articles published during the day land in the *next morning's* Edition (see `rules.md`, Edition rollover).

An Edition is divided into an ordered sequence of **Sections** (katernen).

*Evidence: `recon/edition-structure.md` §"Edition concept", §"Edition rollover".*

## Section (Katern)

A **Section** — in Dutch, **katern** — is a named division of an Edition. The print katernen are the authoritative taxonomy for the mental model:

| Katern | Meaning |
|---|---|
| Voorpagina | The front — the editor's chosen lead stories |
| In het nieuws | Short news briefs |
| Binnenland | Domestic news |
| Buitenland | Foreign news |
| Commerciële Uiting | Advertisements (not editorial) |
| Economie | Economy and business |
| Sport | Sports |
| Wetenschap | Science |
| Opinie | Opinion and editorials |
| Achterpagina | The back — features and commentary |
| Cultuur | Culture and the arts |

A Section has a name, a position in the Edition's ordering, and holds an ordered list of **Articles**. Some Sections (notably **Sport**) have no equivalent index on the website but are fully present in the Edition — the mental model follows the print katernen, never the website navigation.

*Evidence: `recon/edition-structure.md` §"Print katernen", §"The two taxonomies".*

## Article

An **Article** is a single piece of journalism. It belongs to exactly one Section (named in its `articleSection` tag) and carries a stable numeric **Article identifier** (the `a<digits>` suffix) that survives corrections and headline changes. The human-readable headline and its derived address are display-only and may drift.

An Article has: a **Headline**, a **Lead** (the standfirst/lead paragraph), a **Body** (the full running text), a **Byline** (one or more **Auteurs**), a **kicker** (optional topic tag above the Headline), a **section** assignment, and timestamps (created, published, modified).

*Evidence: `recon/edition-structure.md` §"Article identity", §"Byline / author"; `recon/content-delivery.md` §"Article metadata: JSON-LD".*

## Article identifier

The **Article identifier** is the stable numeric identity of an Article, written as `a` followed by digits (e.g. `a4930367`). It is the only durable reference to an Article; the headline-derived address is not stable. The Provider Module keys every fetch off the Article identifier.

*Evidence: `recon/edition-structure.md` §"Article identity".*

## Headline

The **Headline** is the Article's title as the editor set it. It may be revised after publication (see **Correctie**). The Headline is display text, not an identity.

## Lead

The **Lead** is the standfirst — the introductory summary beneath the Headline. It is a candidate for the spoken introduction before the Body is read aloud.

*Evidence: JSON-LD `description` field — `recon/content-delivery.md` §"Article metadata".*

## Kicker

A **kicker** is a short topic label set above the Headline (e.g. "Oekraïne", "Verkiezingen"). It groups an Article under a running theme without being a Section. In the data, kickers appear among the `keywords`.

## Body

The **Body** is the full running text of an Article, made up of ordered paragraphs. The Body is what Gemini reads aloud when no pre-recorded audio exists. It is subscriber-gated: only a logged-in subscriber receives the full Body; a logged-out reader receives the Lead alone.

*Evidence: `recon/content-delivery.md` §"Full body available authenticated", §"Paywall truncation behaviour".*

## Auteur / Byline

An **Auteur** is a named person credited for the Article. The **Byline** is the list of Auteurs (one or more). Each Auteur has a name and a persistent author address (under `/auteur/<name>/`). The Byline is structured data, not a rendered string.

*Evidence: `recon/edition-structure.md` §"Byline / author".*

## Voorpagina

The **Voorpagina** is the front of the Edition — pagina 1 — where the editor places the day's chosen lead stories. It is a Section (katern) in its own right.

The website homepage is **not** the Voorpagina: the homepage is a continuous-news stream ("Niet te missen", latest, most-read) that overlaps with but does not equal the editor's front. An End User asking "wat staat er op de voorpagina?" must be answered from the Edition's Voorpagina katern, never from the website homepage.

*Evidence: `recon/edition-structure.md` §"Voorpagina concept".*

## Lead story

A **Lead story** is an Article the editor chose for the Voorpagina. The Edition data carries these as the curated lead picks (`paperheadlines`). There may be several Lead stories on a given day.

*Evidence: `recon/api.md` §1 "Edition detail" — `paperheadlines[]`.*

## Correctie

A **Correctie** is a post-publication revision to an Article — a factual fix, a headline change, or an appended clarification. A Correctie does not change the Article identifier; it updates the Headline, Body, and the `dateModified` timestamp. The mental model treats a corrected Article as the same Article, evolved.

*Evidence: `recon/content-delivery.md` §"Article metadata" — `dateModified` field; `recon/edition-structure.md` §"Article identity" (the identifier survives headline and address changes).*

## Luister-versie (spoken edition)

The **Luister-versie** is a pre-recorded spoken-word rendering of an Article — a professionally narrated audio file NRC generates for most text-bearing Articles. When a Luister-versie exists, Jaapje can play it directly instead of synthesising the Body through Gemini TTS: lower latency, professional narration, and no text-to-speech artefacts. The Luister-versie is public (not subscriber-gated), even though the written Body is.

Not every Article has a Luister-versie: illustrations and cartoons have no text to narrate. When none exists, the fallback is the Body read via Gemini TTS.

*Evidence: `recon/content-delivery.md` §"Pre-recorded TTS audio" — public MP3, seekable, 92% coverage across 12 surveyed Articles.*

## Commerciële Uiting

A **Commerciële Uiting** is the advertisements katern — not editorial content. It is part of the Edition structure but is never read aloud. The Provider Module skips it when listing Articles.

*Evidence: `recon/edition-structure.md` §"Print katernen" — row 5.*

## Achterpagina

The **Achterpagina** is the back of the Edition — features, commentary, and cultural writing. It is a Section, the counterpart to the Voorpagina.

## Vandaag vs. Archief

**Vandaag** ("today") is the most recent published Edition. The **Archief** is every prior Edition, reaching back to 1970. An operation may target either; the distinction matters because "today's articles" (filed today, possibly not yet printed) is a different concept from "today's Edition" (the issue dated today, containing yesterday's filings).

*Evidence: `recon/edition-structure.md` §"Edition rollover", §"Archive depth".*

---

## Vocabulary not used here

The following are **website mechanics**, not print concepts, and are deliberately absent from this file. They appear only in `spec/binding-spec.md` and `recon/`:

- the address of an Article on the website (derived from its headline)
- the JSON feed addresses and their contract levels
- the session cookie and login handshake
- DOM selectors for Body and Luister-versie

The mental model names *what the newspaper is*; the spec names *how to fetch it*.
