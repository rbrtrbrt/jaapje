# Spike #30 — NRC.nl Case Study Plan

**Created**: 2026-06-22
**Spike**: #30 Provider Binding skill (recon → spec → codegen pipeline)
**Case study**: NRC.nl (newspaper). Stage-1-style hand-written binding, but for a **newspaper** provider instead of the audiobook provider named in the spike.
**Domain anchor**: the **printed edition** is central to the End User's mental model. The website is a derivative surface; ubiquitous language comes from the world of print, not from web jargon.
**Status**: Recon, mental model, binding specification, reference module, and forbid-list tests are implemented. Provider Skill generation, ToolRegistry integration, and the final findings write-up remain open; this does not close issue #30.

## Why NRC, why print-centered

NRC is a good Stage-1 case study precisely because it stresses the spike's central thesis: the Site Mental Model is a *domain* model, not a description of the website. A newspaper's "real" product is the edition; nrc.nl is one rendering of it. If the recon→spec→skill loop can produce a binding whose mental model says "Edition / Section / Article / Voorpagina" (print vocabulary) while the technical binding talks to whatever JSON/DOM nrc.nl exposes, then the loop generalises. Passend Lezen (#2) is simpler because its domain and its web surface align closely; NRC forces the decoupling.

Newspaper-specific simplification vs Passend Lezen: NRC is a **text** provider (read aloud via Gemini TTS per `AGENTS.md`), so there is no media delivery, no DRM, no streaming/seek. This shrinks the recon surface and lets us focus the spike on the recon→spec→skill loop rather than transport mechanics.

## How to read this plan

Each step has a **Produces** line (artifact) and a **Verify** line (a single, checkable pass/fail criterion). Steps are ordered but later recon steps can run concurrently once earlier ones unblock. The plan follows the spike's 4-phase shape (capture → analyze/generate → test → validate) with the two spike-specific insertions (Site Mental Model recon stage; Integrator scope-design dialog).

All artifacts live under `providers/nrc/` (seed binding) with the structure below; spike write-up lives in `docs/`.

```
providers/nrc/
  recon/                 # capture phase
  mental-model/          # DDD domain model (print-centered)
  spec/                  # Binding Spec + canonical CLI contract + strategy note
  module/                # hand-written Provider Module (Stage 1 style)
  skill/                 # generated Provider Skill
  tests/                 # generated/seeded regression + drift canary
```

---

## A. Framing & seed skeleton

**A1 — Framing note**
Produces: `providers/nrc/FRAMING.md` — states the print-edition mental-model anchor, which NRC surface we bind to (nrc.nl website; note e-paper/print as out of scope), and the newspaper simplifications vs #2.
Verify: file exists and names the mental-model anchor in one sentence with no web jargon.

**A2 — Directory skeleton + single-source-of-truth rule file stub**
Produces: the `providers/nrc/` tree above + `providers/nrc/RULES.md` stub (will define exception hierarchy, JSON envelope, error codes, transport selection, naming, drift detection — referenced by all later artifacts, never restated).
Verify: `tree providers/nrc` shows the tree; `RULES.md` has section headings for each rule category.

---

## B. Recon (capture phase — Agent Browser on nrc.nl)

Recon uses Agent Browser (snapshot+ref API). Each recon file must cite the request/snapshot that produced each claim (the spike's "no action without evidence" rule).

**B1 — Access & auth recon**
Produces: `recon/login.md` — paywall model (free vs subscriber content split), login system (cookie / nrc.nl account / OAuth / SAML), credential plumbing, session persistence.
Verify: file states the auth mechanism + which content is subscriber-gated, each backed by an observed request.

**B2 — Backend API surface recon**
Produces: `recon/api.md` — inventory of JSON endpoints (article body, section feeds, edition listings) with method, auth, sample request, replay result, and a contract-stability classification per the strategy ladder (public API → cookie-auth API → UI/DOM → internal intercept).
Verify: every endpoint row has a contract-level label and a replay result (status + a field sanity check).

**B3 — Edition & section structure recon (the print mapping)**
Produces: `recon/edition-structure.md` — maps the print-edition model onto the site: the "edition" concept online (dated? rolling?), section taxonomy (Binnenland, Buitenland, Economie, Wetenschap, Cultuur, Sport, Opinie, …), article identity (slug/id), front-page/voorpagina concept, byline/author.
Verify: every section in the taxonomy has a route *or* API source recorded.

**B4 — Content delivery recon (text only)**
Produces: `recon/content-delivery.md` — whether full article bodies are retrievable when authenticated, and from where (API field vs DOM). Paywall truncation behaviour.
Verify: file states "full body available authenticated: yes/no" with the source location.

**B5 — Selectors recon (only where API doesn't cover)**
Produces: `recon/selectors.md` — Playwright snapshot refs for any UI control not expressible via API (e.g. login button, edition/date picker, paywall overlay dismiss).
Verify: each selector has a snapshot ref + the control it operates.

**B6 — ToS / rate limits / watermarking / DRM recon**
Produces: `recon/tos.md` — ToS posture on automated access, rate limits, redistribution clauses. (DRM/watermarking: N/A for text, state that.)
Verify: file records ToS posture + rate limit; Integrator's per-clause behavioural decision is left blank here (filled in E4).

**B7 — Confidence / coverage rating**
Produces: `recon/rating.md` — binding confidence rating + explicit "resists automation → fall back / flag" path if any recon area is partial.
Verify: rating stated with evidence; no silent partial areas (any gap is flagged).

---

## C. Site Mental Model (print-edition-centered domain model)

This is the spike's novel insertion before codegen. Vocabulary comes from print, not the web. Web terms appear only inside the Binding Spec (E), never here.

**C1 — Ubiquitous Language**
Produces: `mental-model/ubiquitous-language.md` — Edition, Section/Rubriek, Article, Auteur/Byline, Voorpagina, Lead story, Kicker, Correctie. Each term defined.
Verify: grep the file for web jargon (`page`, `route`, `card`, `endpoint`, `slug`) → zero hits.

**C2 — Aggregates & value objects**
Produces: `mental-model/aggregates.md` — Edition (identity = date, contains Sections), Section (name, ordered Articles), Article (headline, byline, body, kicker, published-at). Invariants stated.
Verify: each aggregate has an identity field + at least one invariant.

**C3 — Operations with conditions & error scenarios**
Produces: `mental-model/operations.md` — `list editions`, `list sections of an edition`, `list articles in a section`, `get article` (full body), `search`. Each with preconditions + error scenarios (paywall hit, no edition for date, section empty, article not found).
Verify: each operation has ≥1 error scenario mapped to a typed error from `RULES.md`.

**C4 — Business rules**
Produces: `mental-model/rules.md` — edition rollover time, subscriber-only content boundary, corrections/updates behaviour, today-vs-archive distinction.
Verify: each rule has a pointer to the recon evidence that established it.

**C5 — Workflows as task execution graph (sitemap-style)**
Produces: `mental-model/workflows/` — site orientation file + per-workflow files ("read today's paper", "read a specific section", "find article by topic"). Each action edge: `pre` / `do` / `post` / `fail` / `recover` / `evidence`.
Verify: every `do` edge has a non-empty `evidence` pointer (command or trace).

**C6 — Pitfalls file**
Produces: `mental-model/pitfalls.md` — durable failure modes (paywall redirect, JS-rendered body, locale-dependent accessible labels, edition-rollover timezone).
Verify: each pitfall has a named detection signal.

---

## D. Canonical CLI contract + Integrator scope dialog (analyze phase)

**D1 — Canonical verb set, mapped to NRC aggregates**
Produces: `spec/cli-contract.md` — verb set for a text provider: `list`, `get`, `search` (no `download`/`stream`). Each verb mapped to NRC aggregates with signatures. Resolves the spike's open question on `stream` vs `download` for non-media providers (document: neither applies to NRC; contract allows a provider to expose a subset).
Verify: each verb has an NRC mapping + a JSON output shape sketch.

**D2 — Integrator scope-design dialog (recorded)**
Produces: `spec/scope-dialog.md` — the constrained dialog deciding which operations to expose (e.g. do we expose `search` in v1?), constrained to the canonical contract.
Verify: dialog recorded as decisions, each decision tied to a verb from D1.

**D3 — Forced strategy note (strategy-selection ladder)**
Produces: `spec/strategy-note.md` — per operation: chosen source, contract level, observed evidence, and — if an internal-unstable source is chosen — explicit justification of why every more-stable alternative is unsuitable. Forbids "upgrading" a stable UI/DOM impl to an undocumented internal API.
Verify: every operation has a contract-level + evidence row; any internal-unstable row has a justification paragraph.

---

## E. Binding Spec (technical control file)

**E1 — Login & credential plumbing**
Produces: `spec/binding-spec.md` (login section) — references `recon/login.md`; credentials come from env/secret store at runtime.
Verify: no credential values present; section names the env var(s) used.

**E2 — API inventory + transport ladder rung**
Produces: `spec/binding-spec.md` (transport section) — which rung NRC needs (plain HTTP / curl_cffi / remote browser) and why.
Verify: rung chosen with a reason referencing B2 replay results.

**E3 — Client-side routing map + selectors**
Produces: `spec/binding-spec.md` (routing/selectors section) — cross-references `recon/selectors.md`.
Verify: every selector in B5 is referenced here or marked "not needed at runtime".

**E4 — Rate limits enforced + ToS Integrator decision**
Produces: `spec/binding-spec.md` (limits/ToS section) — rate limit to enforce + the Integrator's per-clause ToS behavioural decision (the spike's rule: ToS not honoured by default; Integrator decides per clause).
Verify: each ToS clause from B6 has an explicit "honour / ignore + why" decision.

**E5 — Two-layer overlay scheme**
Produces: `spec/binding-spec.md` (overlay section) — declares the seed (this binding) vs device-local overlay (drift notes, health flags) boundary; local overlay wins by stable id, never edited into seed at runtime.
Verify: section states the promotion/re-recon path from overlay → seed.

---

## F. Hand-written Provider Module (generate phase, Stage-1 style)

Hand-written (not codegenned) per the spike's Stage 1 — NRC stands in for Passend Lezen as the reference binding.

**F1 — Rule file finalised + module skeleton**
Produces: `providers/nrc/RULES.md` final + `module/nrc.py` skeleton: typed exception hierarchy (auth / rate-limit / network / server / not-found / empty-result / argument), JSON envelope, error codes.
Verify: `python -c "import providers.nrc.module"` succeeds; each exception maps to a code string in `RULES.md`.

**F2 — `list` implementation (editions / sections / articles)**
Produces: `list` command in `module/nrc.py` using the transport rung from E2.
Verify: run in machine-readable mode → JSON with edition/section/article lists; **protocol-leak smoke check** passes (no raw HTML/protocol chunks, no empty arrays where data expected).

**F3 — `get article` implementation (full body, paywall handled)**
Produces: `get` command. Paywall handled via authenticated session from E1.
Verify: run → full body returned for a known subscriber article; smoke check passes.

**F4 — `search` implementation** (if in scope per D2)
Produces: `search` command.
Verify: run → matches returned; smoke check passes.

**F5 — Rate-limit enforcement**
Produces: rate limiter in module per E4.
Verify: a test that fires requests above the limit triggers a `rate-limit` typed error, not a ban/429 from the server.

**F6 — Silent-failure forbid-list tests**
Produces: `tests/test_forbid_list.py` — asserts no silent empty-return on a fetch that should yield data, no sentinel rows, no silent arg clamping; each forbidden pattern raises its named typed error.
Verify: `pytest tests/test_forbid_list.py` green.

---

## G. Generated Provider Skill

**G1 — Generate the Provider Skill**
Produces: `skill/nrc.md` (or `.yaml`) — YAML-frontmatter `description` (when the runtime Agent should reach for it) + sections: commands, examples, JSON output shapes, auth requirements, agent tips. **Embeds the print-edition mental-model subset** (ubiquitous language + aggregates + operations from C).
Verify: skill file uses print vocabulary (Edition/Section/Article), not web jargon; grep for web jargon → zero hits.

**G2 — Skill examples match module output**
Produces: cross-check between `skill/nrc.md` examples and actual module JSON.
Verify: each JSON example in the skill is byte-identical (modulo pattern-asserted fields) to a real module run.

---

## H. End-to-end validation (validate phase)

**H1 — Voice end-to-end**
Produces: a recorded session. End User says (Dutch) "lees me het binnenland van vandaag voor" → Gemini calls the NRC tool via `ToolRegistry` in-process → article bodies read aloud via TTS.
Verify: recorded session completes; the Agent's spoken language uses print vocabulary (says "rubriek Binnenland", not "de Binnenland-pagina").

**H2 — Drift canary**
Produces: `tests/test_canary.py` — exercises `list` + `get` against live nrc.nl, asserting on **patterns** (URL/date/ID format, `notEmpty` on core fields, bounded row counts), not exact values.
Verify: `pytest tests/test_canary.py` green against live site.

**H3 — Adapter-health write-back (lighter-weight drift)**
Produces: health-status write-back in the module (`healthy`/`suspect`/`broken`) to the local overlay on drift-shaped failures.
Verify: a test that simulates a selector/endpoint break flips status to `suspect` and the module follows its documented fallback path from C5.

---

## I. Spike write-up

**I1 — Findings doc**
Produces: `docs/spike-30-nrc-findings.md` — what the print-centered mental model taught us about the recon→spec→skill loop; open questions resolved/remaining (Agent Browser invocation shape; canonical verb set now evidenced by a text provider; stream-vs-download resolved as "contract allows a subset"); mapping to spike #30 acceptance criteria; recommendation on generalising the meta-skill (Stage 3).
Verify: doc answers each Stage-1 acceptance criterion from #30 with pass/partial/fail + evidence pointer.

---

## Open questions this case study should resolve

- Agent Browser invocation shape for recon (subprocess + JSON over snapshot+ref) — confirmed/refuted by B1–B7.
- Canonical verb set — evidenced by a **text** provider (subset: `list`/`get`/`search`), complementing #2's media provider.
- `stream` vs `download` — resolved: neither applies to NRC; contract permits a provider to expose a verb subset.
- Whether a print-centered mental model survives a website whose structure is web-first — the core thesis test; answered in I1.

## Out of scope for this case study

- NRC e-paper / print edition as a separate surface (we bind to nrc.nl; print is the *mental model*, not the surface).
- Codegen automation (that's spike #30 Stage 2; this case study hand-writes the module, Stage-1 style).
- Admin/sysop surfaces of nrc.nl.
