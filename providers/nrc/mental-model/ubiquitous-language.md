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

The edition date is the date printed on the masthead, **not** the moment an article was filed. An Edition may contain Articles published on different dates, including its own date; publication time does not prove edition membership.

An Edition is divided into an ordered sequence of **Sections** (katernen).

*Evidence: `recon/edition-reading-2026-10.md`, dated-edition membership recheck; earlier `recon/edition-structure.md`.*

## Section (Katern)

A **Section** — in Dutch, **katern** — is a named division of an Edition. Names and ordering belong to that Edition, not a universal fixed list. Examples include the following; Weekend, Opinie & Debat and historical supplements may also occur:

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

An **Article** is a single piece of journalism with a stable **Article identifier** (`a` followed by digits) that survives corrections and headline changes. An Article can occur in several Sections or on several paginas, and in more than one Edition. Its subject category is not its placement in the printed paper.

An Article can have a **Headline**, a **Lead** (the standfirst/lead paragraph), a **Body** (the full running text), a **Byline** (one or more **Auteurs**), a **kicker** (optional topic tag above the Headline), subject categories and publication/revision dates. Unknown details stay unknown. The dated paper's Headline may differ from a subsequently revised Headline.

*Evidence: `recon/edition-structure.md` §"Article identity", §"Byline / author"; `recon/content-delivery.md` §"Article metadata: JSON-LD".*

## Article occurrence

An **Article occurrence** is one Article's placement in a particular Edition, Section and print pagina. An Article can have multiple occurrences without becoming several Articles. A front-page announcement and its continuation can refer to the same complete Article.

## Selection and choice list

A **Selection** is an ordered set of distinct Articles chosen from a stated newspaper scope. A **Choice list** is a bounded group of choices presented from that Selection; “the third one” refers to that particular list, not to a later list or the whole Edition.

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

The **Body** is the complete editorial text of an Article: ordered paragraphs, headings and list items. Captions are distinct from running text; promotions and references to other Articles are not part of this Body. Access may be complete, partial or unavailable. A current reading of an old Edition can retrieve a revised Body; it is not automatically the originally printed wording. Gemini narration is an explicitly chosen reading of authorized text, not an automatic consequence of missing NRC audio.

*Evidence: `recon/content-delivery.md` §"Full body available authenticated", §"Paywall truncation behaviour".*

## Auteur / Byline

An **Auteur** is a named person credited for the Article. The **Byline** is the list of Auteurs (one or more). Each Auteur has a name and a persistent author address (under `/auteur/<name>/`). The Byline is structured data, not a rendered string.

*Evidence: `recon/edition-structure.md` §"Byline / author".*

## Voorpagina

The **Voorpagina** is the front of the Edition — pagina 1 — where the editor places the day's chosen lead stories. It is a Section (katern) in its own right.

The website homepage is **not** the Voorpagina: the homepage is a continuous-news stream ("Niet te missen", latest, most-read) that overlaps with but does not equal the editor's front. An End User asking "wat staat er op de voorpagina?" must be answered from the Edition's Voorpagina katern, never from the website homepage.

*Evidence: `recon/edition-structure.md` §"Voorpagina concept".*

## Lead story

A **Lead story** is an Article given editorial prominence on the Voorpagina or within a Section. Being listed first does not by itself establish that designation. If the evidence does not identify the editor's opening Article, that distinction remains unknown.

*Evidence: `recon/edition-reading-2026-10.md`, prominence and ordering limitations.*

## Correctie

A **Correctie** is a post-publication revision to an Article — a factual fix, a headline change, or an appended clarification. A Correctie does not change the Article identifier; it updates the Headline, Body, and the `dateModified` timestamp. The mental model treats a corrected Article as the same Article, evolved.

*Evidence: `recon/content-delivery.md` §"Article metadata" — `dateModified` field; `recon/edition-structure.md` §"Article identity" (the identifier survives headline and address changes).*

## Luister-versie (spoken edition)

The **Luister-versie** is NRC's spoken rendering of an Article, which may use synthesized speech. Its existence, duration and wording must be checked for the particular Article. A downloadable recording does not establish unrestricted rights, human narration, perfect recitation or equivalence to the originally printed wording.

Not every Article has a Luister-versie or readable Body. Explicitly selected Gemini narration is an alternative only when authorized text exists; a cartoon or unavailable Body is not a narration fallback.

*Evidence: `recon/edition-reading-2026-10.md` and `recon/gemini-tts-2026-10.md`; the earlier small audio sample is not a universal coverage guarantee.*

## Commerciële Uiting

A **Commerciële Uiting** is the advertisements katern — not editorial content. It is part of the Edition structure but is never read aloud. The Provider Module skips it when listing Articles.

*Evidence: `recon/edition-structure.md` §"Print katernen" — row 5.*

## Achterpagina

The **Achterpagina** is the back of the Edition — features, commentary, and cultural writing. It is a Section, the counterpart to the Voorpagina.

## Vandaag vs. Archief

**Vandaag** means the exact local calendar date; **nieuwste krant** means the most recent available Edition. These are not interchangeable on a non-publication day. The **Archief** contains historical Editions, but a selectable year does not prove complete readable coverage. Article publication dates remain distinct from Edition dates.

*Evidence: `recon/edition-reading-2026-10.md`, archive/date selection and coverage limits.*

---

## Vocabulary not used here

The following are **website mechanics**, not print concepts, and are deliberately absent from this file. They appear only in `spec/binding-spec.md` and `recon/`:

- the address of an Article on the website (derived from its headline)
- the JSON feed addresses and their contract levels
- the session cookie and login handshake
- DOM selectors for Body and Luister-versie

The mental model names *what the newspaper is*; the spec names *how to fetch it*.
