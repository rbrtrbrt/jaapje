# B3 — Edition & Section Structure Recon (the print mapping)

**Provider**: NRC.nl
**Date**: 2026-06-22
**Recon session**: `nrc-recon` (authenticated)

## The two taxonomies (key decoupling finding)

NRC exposes **two different section taxonomies**, and they do not align 1:1. This is the central evidence for the spike's thesis: the website structure is web-first, the print edition is print-first, and the mental model must follow print.

### Print katernen (from the "Digitale krant" e-paper dropdown)

Observed on `/krant/2026/06/22/` — the `combobox "Direct naar"` lists the katernen of the day's edition:

| # | Katern (print) | Notes |
|---|---|---|
| 1 | Voorpagina | Front page — page 1 |
| 2 | In het nieuws | "In the news" — short news briefs |
| 3 | Binnenland | Domestic news |
| 4 | Buitenland | Foreign news |
| 5 | Commerciële Uiting | Ads (not editorial) |
| 6 | Economie | Economy / business |
| 7 | Sport | Sports |
| 8 | Wetenschap | Science |
| 9 | Opinie | Opinion / editorials |
| 10 | Achterpagina | Back page |
| 11 | Cultuur | Culture / arts |

### Website section nav (from homepage header)

Observed in the logged-out/homepage snapshot (`@e107`–`@e117`):

| Website section | Route | Print katern equivalent |
|---|---|---|
| Binnenland | `/index/binnenland/` | Binnenland |
| Buitenland | `/index/buitenland/` | Buitenland |
| Economie | `/index/economie/` | Economie |
| Den Haag | `/index/den-haag/` | (no print equivalent — The Hague bureau, web-only) |
| Cultuur | `/index/cultuur/` | Cultuur |
| Wetenschap | `/index/wetenschap/` | Wetenschap |
| Opinie | `/index/opinie/` | Opinie |
| Boeken | `/index/boeken/` | (no print equivalent — Books supplement, separate) |
| Leven | `/index/leven/` | (no print equivalent — Lifestyle, web/magazine) |
| Carrière | `/index/carriere/` | (no print equivalent — Careers, web-only) |

**Mismatches that matter for the mental model:**
- **Sport** exists as a print katern but has **no website section route** in the main nav. Sport articles are tagged `articleSection: "sport"` in JSON-LD (see B4) but must be reached via the krant or search, not a website section index.
- **Voorpagina / Achterpagina / In het nieuws / Commerciële Uiting** are print-only katernen with no website route — they exist only in the e-paper.
- **Den Haag / Boeken / Leven / Carrière** are website-only sections with no print katern.
- The website nav is a **continuous-news stream** taxonomy; the print katernen are an **edition-layout** taxonomy.

**Verify gate met**: every website section has a route (all 10 return HTTP 200, checked via `curl`). Print katernen have a krant-page anchor (`#101`, `#201`, …), not a website route — recorded as such.

## Edition concept

**An Edition = a dated issue of a title.** Confirmed by the digitale krant:

- **URL pattern**: `/krant/YYYY/MM/DD/` (e.g. `/krant/2026/06/22/`). The date is the edition's identity.
- **Archive depth**: editions go back to **1970** (Krantenoverzicht year dropdown starts at 1970). Monthly + daily grids.
- **Multiple titles**: the archive combobox offers five titles — `NRC`, `nrc.next`, `NRC ochtend`, `Algemeen Handelsblad`, `Nieuwe Rotterdamsche Courant`. The latter two are historical titles merged into NRC in 1970 (archive only).
- **Edition identity** = (title, date). The default/binding title is `NRC`.

### Edition rollover (today vs. archive)

The print edition's date is the **day after** most articles' publication date. Evidence: the `/krant/2026/06/22/` edition contains articles dated `2026/06/21` (e.g. `…-a4930367`, published 2026-06-21T09:32:27Z). Articles published during the day land in the **next morning's** printed edition.

Implication for the mental model: "today's edition" = today's `/krant/YYYY/MM/DD/`; "today's articles" (website) = articles published today, which may not yet be in a printed edition. The two concepts diverge. The End User's mental model (print) tracks the **edition date**, not the publication timestamp.

## Voorpagina concept

The **Voorpagina** is a print katern — page 1 of the day's edition (`/krant/YYYY/MM/DD/#101`). It is the editor's curated lead stories.

The **website homepage** (`https://www.nrc.nl/`) is **not** the Voorpagina. It is a continuous-news stream ("Niet te missen", latest, most-read) that overlaps with but does not equal the day's front page. The End User asking "wat staat er op de voorpagina?" must be routed to `/krant/YYYY/MM/DD/` (katern Voorpagina), not the homepage.

## Article identity

**URL pattern**: `/nieuws/YYYY/MM/DD/<slug>-a<numeric-id>`

- The `a<numeric-id>` suffix (e.g. `a4930367`) is the **stable article identity**. It survives slug changes (corrections, A/B headline tests).
- The date in the URL is the **publication date**, not the edition date (see rollover above).
- Slug is derived from the headline; not stable across edits.

Evidence: `https://www.nrc.nl/nieuws/2026/06/21/het-belangrijkste-…-a4930367` — ID `4930367`.

## Byline / author

Authors are exposed as structured `Person` objects in JSON-LD (see B4 for full content-delivery detail):

```json
"author": [
  {"@type": "Person", "name": "Steven Derix", "url": "https://www.nrc.nl/auteur/steven-derix/"},
  {"@type": "Person", "name": "Rob Schoof",   "url": "https://www.nrc.nl/auteur/rob-schoof/"}
]
```

- Author URL pattern: `/auteur/<slug>/`
- Multiple authors supported (array).
- The visible byline DOM duplicates names (rendering artefact); JSON-LD is the clean source.

## Section tag on articles

Each article carries its section in JSON-LD `articleSection` (e.g. `"articleSection": "buitenland"`). This is the **authoritative section** for the article, independent of which website index or krant katern surfaces it. The mental model's Section aggregate keys off this field.

## Confidence

**High.** Both taxonomies captured from live UI (krant dropdown + website nav). All website routes verified 200. Article identity pattern confirmed across 3+ articles. Edition rollover confirmed by date mismatch between article URLs and krant edition date.

## Evidence artifacts

- `evidence-krant-edition.png` — digitale krant viewer showing katernen dropdown
- `evidence-krantenoverzicht.png` — edition archive (year dropdown 1970–2026, titles)
- Network log: `papi/api/v2/user/me/stats/issue-opened?pub_code=nh&pub_date=2026-06-22` (edition stats API)
