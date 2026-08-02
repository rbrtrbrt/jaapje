# C5 — Workflows: Site Orientation

This orients the reader (the runtime Agent, or a human re-conducting recon) to how the printed-edition domain is navigated. The mental model is a newspaper, not a website; the workflows below are "how a reader moves through the paper," expressed as a task execution graph.

Each workflow file uses a uniform edge schema:

- **pre** — precondition that must hold before the step.
- **do** — the operation performed (names an operation from `operations.md`). **Every `do` edge carries a non-empty `evidence` pointer** to the recon that verified its data source.
- **post** — what holds after a successful step.
- **fail** — the typed error raised on failure (from `RULES.md`).
- **recover** — the documented fallback path (see `pitfalls.md` for detection signals).
- **evidence** — pointer to the recon file + section that substantiates the `do`.

---

## The four workflows

| Workflow | File | What the End User wants |
|---|---|---|
| Read today's paper | `read-todays-paper.md` | "Lees me de krant van vandaag voor" — the front and lead stories of the current Edition. |
| Read a specific Section | `read-a-section.md` | "Lees het binnenland van vandaag" — one katern of a (default: today's) Edition. |
| Find Articles by topic | `find-by-topic.md` | "Zoek artikelen over drones" — keyword search across the archive. |
| Listen to an Article | `listen-to-an-article.md` | "Lees dit artikel voor" / "Speel de luister-versie" — get the spoken rendering of one Article, preferring the Luister-versie. |

## How workflows compose

- **Read today's paper** is O1 → O2 → O3(Voorpagina) + O4/O5 per Lead story.
- **Read a specific Section** is O2 → O3(Section) → O4/O5 per Article.
- **Find by topic** is O6 → O4/O5 per match.
- **Listen to an Article** is O5 (with O4 as fallback).

All four share the auth pre-check (a valid subscriber session for any operation that touches the Body) and the courtesy rate limit (enforced client-side before each fetch).

## Orientation: where the mental model and the website diverge

The reader who thinks in print will ask for things the website does not surface directly. The workflows direct these to the print-correct source:

| Reader intent | Wrong source (website-first) | Right source (print-first) |
|---|---|---|
| "wat staat er op de voorpagina?" | the website homepage | the Edition's Voorpagina katern (O3) |
| "het sport-katern" | (no website section exists) | the Edition's Sport katern via O2/O3 |
| "de krant van vandaag" | today's filed Articles | today's *Edition* (yesterday's filings) |
| "luister dit artikel" | synthesize the Body | the Luister-versie first, Body+TTS as fallback |

This divergence is the spike's central thesis: the mental model is the printed edition, and the binding fetches from whatever the website exposes to satisfy it.
