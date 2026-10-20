# Agent Memory OSS Research: Honcho, Mem0, Zep/Graphiti, Letta, Hindsight

## Purpose and context

This document preserves the findings of a research pass into five open-source
agent-memory projects, done to inform Jaapje's memory/habits design (see PRD,
issue #1 — Agent Memory and Habits and Learning System sections). The goal was
NOT to find a drop-in memory backend, but to (a) sanity-check the PRD's
existing design (markdown files in `memory/`, domain-specific validated
mutation tools, a periodic habit-analysis job, preferences-override-habits),
and (b) mine each project's prompts, rules, and architectural ideas for
reusable material, ahead of a later converge/synthesise step.

> **Historical file names.** This research predates the #31 revision. Names such as
> `habits.md`, `preferences.md`, `contacts.md`, `books.md` and `memory/*.md` below refer
> to the earlier monolithic layout. The built system uses per-domain directories
> (`people/`, `books/`, `preferences/`, `notes/`, `habits/`) with pinning and on-demand
> `readMemory`, and `recordHabit` is not an agent tool; see
> [ADR-0001](adr/0001-markdown-memory-substrate.md).

**Recurring verdict across all five projects: do not adopt any of them as the
memory substrate.** Every one of them was rejected as a substrate for
overlapping reasons rooted in the PRD's actual constraints:

- **US46 / US59 (human-readable, caregiver-editable markdown):** every
  project stores memory in an opaque database (Postgres, Postgres+pgvector,
  Neo4j/graph, or a full agent-runtime DB), not something a caregiver can
  open and edit by hand.
- **"No generic `writeMemory`" (validated domain tools only):** the PRD
  deliberately avoids letting an LLM freely write arbitrary memory, to
  prevent hallucinated tool calls from corrupting state. Every project's core
  mechanism *is* an LLM deciding what to write (Honcho's deriver, Mem0's
  `add()`, Graphiti's extractor, Letta's self-editing tools, Hindsight's
  `retain()`).
- **Single-process Python, Pi 4 hardware:** all five require extra
  infrastructure (Postgres, Postgres+pgvector, Neo4j/FalkorDB/Neptune, or a
  full agent-runtime server) that is heavy for a single-user device whose
  priority is a reliable voice loop.
- **Voice-loop latency:** the PRD targets a fast wake-to-response cycle with
  fresh, pre-warmed Gemini Live sessions. Several projects add LLM round-trips
  on the critical path (Honcho's dialectic, Letta's synchronous self-edit,
  Hindsight's 8K-token retrieval budget) or require a second LLM
  provider/dependency for background extraction, widening cost and
  data-egress surface.
- **Reliability track record for a vulnerable user:** documented real-world
  failure modes (memory pollution, duplicate/misattributed facts, junk
  accumulation, staleness) are unacceptable for a 92-year-old's daily-use
  device where a caregiver cannot always intervene quickly.
- **Untested for Dutch voice transcripts:** all five are tuned for English,
  typed-chat input; none have been validated against Dutch ASR output from an
  elderly speaker.

Despite rejecting adoption, each project surfaced genuinely good ideas and
reusable prompt/rule text (all reviewed projects are Apache-2.0 or MIT,
usable freely). Those are catalogued per-project below, with a cross-project
convergence summary at the end.

---

## 1. Honcho (Plastic Labs)

### Overview

Open-source (AGPL-3.0), ~5.4k★, from Plastic Labs. Tagline: "stateful agents
that understand changing people over time." Peer-centric, reasoning-first
memory backend.

**Architecture:** two services —
- **Storage** (synchronous FastAPI API): workspaces → peers → sessions →
  messages, backed by PostgreSQL + pgvector, optional Redis cache.
- **Insights** (asynchronous background worker, the "deriver"): consumes a
  queue, runs LLM reasoning to extract *conclusions* about each peer, builds
  *representations*, *peer cards*, session summaries, and periodic "dream"
  consolidation (deductive/inductive/abductive reasoning every ~8h).

**Query surface:** `peer.chat()` (LLM-powered "dialectic" Q&A about the user,
with reasoning levels minimal→low→medium→high→max), `peer.representation()`
(low-latency snapshot), peer cards, hybrid BM25+vector search,
`session.context()` (prompt-ready bundle).

**Deployment:** managed cloud (`api.honcho.dev`, ~$2/M tokens ingested,
$0.001+/query, uses Plastic Labs' "Neuromancer" models) or self-host via
Docker (Postgres+pgvector, Redis, Python 3.10+/uv, plus your own LLM
provider). Self-hosting with local models is possible but more setup.

**Integrations:** Claude Code, OpenCode, OpenClaw, Hermes Agent, generic MCP.
Tools: `honcho_profile`, `honcho_search`, `honcho_context`, `honcho_conclude`.

**Documented real-world problems:**
- Issue #598 — peer memory "hilariously polluted," duplicated/irrelevant/
  dismissed facts resurfacing, and *no clean wipe mechanism* (must hose
  Postgres or rename the peer).
- Issue #494 — self-hosted deriver didn't run automatically; messages
  ingested but peer cards/context/search stayed empty.
- Issue #817 — deriver misattributes AI-agent speech to the human user in
  multi-peer sessions.
- Hermes issue #43731 — memory file migration re-ran every session, flooding
  the deriver with duplicate facts.
- Changelog: repeated fixes to `times_derived` pinned at 1 (freezing stale
  conclusions at the front of injected context), memory leaks, summary bugs
  — an actively-churning, not-yet-stable core.
- Community sentiment (r/hermesagent): self-hosted Honcho generates
  noise/dedup bloat; "doesn't really work well in reality right now"; one
  user switched to Hindsight.

### Fit reasoning (why rejected)

- Multi-service stack (FastAPI + Postgres+pgvector + Redis + deriver
  worker(s)) vs. the PRD's single-process design.
- Conclusions stored in a Postgres vector DB — opaque, not caregiver-editable
  — directly conflicts with US46/US59.
- Dialectic chat adds an LLM round-trip per turn; deriver runs on every
  message; dream every ~8h — latency/cost unsuited to the voice loop, where
  the PRD's cheap once-daily text-only habit analysis is far cheaper and
  more predictable.
- Documented pollution/misattribution/staleness bugs are trust-destroying for
  a 92-year-old's daily device with no easy wipe mechanism.
- Requires its own LLM provider for deriver/dialectic — second data-egress
  path, complicating the PRD's R8 degradation model (which assumes a single
  Gemini dependency).
- Redundant with the PRD's already-planned habit analysis + memory-summary
  seeding, which achieve the same continuity goal more cheaply.

### Good ideas to take inspiration from

1. **Explicit user-vs-agent peer separation.** Model user and AI agent as
   distinct actors; a dual-peer `observeOthers`-style flag prevents deriving
   "user preferences" from something the *agent* said. Directly pre-empts the
   misattribution bug (#817). Cheap fix: tag every behavior-log event with
   `actor: user | agent`.
2. **Reasoning levels for habit analysis.** Honcho's minimal→max tiers map to
   a fast/cheap *weekly* pattern-detection pass plus an occasional *deeper*
   monthly pass that synthesizes longer-term shifts.
3. **"Dreaming" as scheduled consolidation.** A periodic (e.g. monthly)
   background job that re-reads the whole behavior log + `habits.md` +
   `preferences.md` and produces a consolidated `user_profile.md` — kept as
   plain markdown (unlike Honcho's opaque DB) so it stays caregiver-editable.
4. **Peer cards as a generated prompt artifact.** A compact, *generated*
   `memory/_profile_card.md` regenerated periodically, as the only
   personalization injected into the system prompt by default; full detail
   fetched on demand via `readMemory()`.
5. **Deduplication / reinforcement counting.** Track confidence/observation
   count per habit line so one-off events don't overwrite stable patterns,
   and stale habits age out. (Honcho's own `times_derived` counter was buggy
   for a long stretch — implement the *idea*, not their broken version.)
6. **Session-scoped, token-bounded context.** A `summarizeMemory(topic,
   tokenBudget)` helper so the agent can pull "just enough" context on a
   topic instead of a whole file.
7. **Query-scoped memory reads.** Let memory-reading tools accept a `query`
   so Python can grep/filter before returning, instead of always dumping a
   whole file (relevant as files like `contacts.md` grow over years).

### Reusable prompts/rules (Apache/AGPL note: AGPL-3.0, usable for a personal
single-device project)

1. **`minimal_deriver_prompt` (`src/deriver/prompts.py`).** Extracts explicit
   atomic facts about a target peer from a message stream: absolute-date
   normalization ("June 26" not "yesterday"), speaker-attribution rules,
   "self-contained, contextualized" observation format, worked examples. Maps
   almost 1:1 onto a daily habit-analysis call (target peer = user).
2. **The dialectic agent system prompt (`src/dialectic/prompts.py`).** The
   single most reusable block found in Honcho:
   - Workflow ordering (analyze query → check preferences first → gather →
     synthesize).
   - **Contradiction handling** — present both, ask which is correct
     (directly serves the "preferences vs habits disagree" case).
   - **Updated-information handling** — search for "changed/rescheduled/
     moved/now"; more recent supersedes older.
   - Enumeration/aggregation discipline — mandatory dedup, cross-referencing,
     "could there be more?" self-check.
   - **Anti-fabrication rule:** "A confident 'I don't know' is ALWAYS
     correct; fabricating is ALWAYS wrong." — candidate for verbatim
     inclusion in Jaapje's `base.md`.
   - "Read their mind" tone instruction — helpful and specific, not
     pedantic.
3. **Deduction + Induction specialist prompts (`src/dreamer/specialists.py`).**
   Two reasoning modes: **DeductionSpecialist** ("think like a detective")
   for explicit fact updates/contradictions with sources required; and
   **InductionSpecialist** ("think like a psychologist") for behavioral
   patterns/preferences with confidence tiers by evidence count (2=low,
   3–4=medium, 5+=high). Maps to a daily deduction-style pass (extract
   explicit facts) plus a monthly induction-style pass (synthesize patterns
   with confidence).
4. **Peer-card format conventions.** Four allowed prefixes (`IDENTITY:`,
   `ATTRIBUTE:`, `PREFERENCE:`, `RELATIONSHIP:`) with dedup and a 40-entry
   cap — a ready-made bounded schema for a generated `_profile_card.md`.
5. **Surprisal-driven hinting (`src/dreamer/orchestrator.py` +
   `surprisal.py`).** Before a deep analysis pass, rank observations by
   novelty/anomaly and feed the top-N as exploration hints. Portable in
   simplified form: before a monthly pass, flag observations that differ
   from the running `habits.md` baseline and pass those as explicit hints.

### Explicitly not worth taking
CLI skills (`honcho-integration`, migration skills) — tied to wiring
Honcho's SDK/DB; the tool-execution scaffolding and deriver queue/consumer
machinery — plumbing, not prompt content.

---

## 2. Mem0

### Overview

Open-source (Apache 2.0), ~59.2k★, YC S24, $24M Series A (Oct 2025). The most
widely adopted open-source "memory layer." Extracts facts from conversations
via LLM, stores/retrieves them, injects into prompts.

**Architecture:**
- **Vector store** (Qdrant default, pgvector/Pinecone/etc. supported):
  semantic memory embeddings.
- **Entity store:** extracted entities linked across memories, with an
  integer-ID mapping trick to avoid LLM hallucination on UUIDs.
- **History:** SQLite log of every add/update/delete.
- Optional **graph store** (Neo4j) — **removed in v3 OSS**, replaced by
  built-in entity linking.

**Extraction pipeline:**
1. `add(messages, user_id)` → LLM extracts "facts" (`FACT_RETRIEVAL_PROMPT` /
   v3 `ADDITIVE_EXTRACTION_PROMPT`).
2. (v2) New facts compared against existing memories; LLM decides
   `ADD`/`UPDATE`/`DELETE`/`NONE` per memory (`DEFAULT_UPDATE_MEMORY_PROMPT`).
3. **v3 (Apr 2026) changed to single-pass ADD-only extraction** — "memories
   accumulate; nothing is overwritten," with `linked_memory_ids` for
   graph-like linking; retrieval does the reconciliation instead of the
   write path.
4. Entities extracted/embedded/linked for retrieval boosting.
5. **Retrieval:** multi-signal fusion — semantic + BM25 keyword + entity
   matching, scored in parallel, with temporal reasoning to rank the right
   dated instance.

**Deployment:** managed cloud, self-hosted server (`docker compose up` — now
needs Postgres+pgvector, an auth wizard, and its own LLM/embedding keys), or
as a library (`pip install mem0ai`, needs OpenAI key by default plus your own
vector DB). Default LLM `gpt-5-mini`, default embedding
`text-embedding-3-small`.

**Benchmarks (self-reported, v3):** LoCoMo 91.6, LongMemEval 94.8, BEAM 1M
64.1; ~7K tokens, ~1s p50 latency.

**Documented real-world problems (the most damaging findings across all five
projects):**
- **Issue #4573:** an audit of 10,134 production mem0 entries over 32 days
  (two extraction models: gemma2:2b then Claude Sonnet 4.6) found **97.8%
  were junk**; only 38 entries were clean. The 2B model **fabricated a
  fictional user "John Doe"** across 6+ days. Junk categories were
  extraction-layer problems that message-level filtering could not reach.
- **Staleness (r/AI_Agents):** "after six months of daily use, retrieval
  quality gradually degrades because nothing governs temporal relevance. Old
  facts and current facts compete equally." (v3's ADD-only design means
  *nothing is ever removed*.)
- **RankSquire analysis:** v0.8.2 scores 91.6 on LoCoMo but only **49.0%
  effective accuracy after 30 days** at a 38% staleness rate.
- **Community consensus:** Mem0 is fine for "long-term stuff" but too heavy
  for every turn of fast conversation; keep a local sliding window for
  immediate context.
- **v3 churn:** graph store removed, UPDATE/DELETE events removed from
  `add()`, custom prompt keys renamed — actively breaking API surface.

Also ships: reference/pipeline skills (`mem0-integrate`,
`mem0-test-integration`, `mem0-oss-to-platform`, `mem0-vercel-ai-sdk`), an MCP
server, a CLI, and a dual `AGENTS.md`/`LLM.md` repo-doc convention.

### Fit reasoning (why rejected)

- Self-hosted Mem0 needs Postgres+pgvector + auth wizard + Docker + its own
  LLM/embedding keys; library mode still needs a vector DB + OpenAI keys.
  Heavier infra than the PRD's single-process markdown design.
- Opaque vector embeddings + entity records + SQLite history log — same
  US46/59 conflict.
- **Issue #4573's junk-accumulation finding is the decisive rejection
  reason:** Mem0's `add()` is exactly the generic, LLM-driven write the PRD
  forbids ("no generic `writeMemory`"), and it demonstrably produces
  fabricated people and 97.8% junk in real production use. Unacceptable for
  a 92-year-old's device.
- v3's ADD-only design means the store grows unbounded with no governance —
  opposite of the PRD's curated preferences-override-habits, stale-habits-
  age-out design.
- ~1s p50 retrieval latency plus an extraction LLM call on every `add` —
  too slow/costly for the voice loop; the PRD's markdown read/seed is
  microseconds.
- Redundant with the PRD's design at Jaapje's actual scale (dozens of
  preferences, not thousands of memories).
- Untested on Dutch voice transcripts with possible ASR errors.

### Good ideas to take inspiration from

1. **ADD/UPDATE/DELETE/NONE decision taxonomy** (even though v3 dropped it,
   the taxonomy is a clean mental model): is a new observation genuinely new
   (ADD), a change to an existing value (UPDATE), a contradiction (DELETE),
   or already known (NONE)? Bake into domain-tool validation logic — e.g. a
   contradiction between a new observation and `habits.md` should be
   flagged, not silently overwritten.
2. **Memory linking via `linked_memory_ids`** — graph-without-a-graph. For
   markdown: cross-file references, e.g. a `habits.md` entry links to the
   `preferences.md` key it relates to.
3. **Temporal grounding discipline.** Resolve ALL relative references
   ("yesterday") to absolute dates using the *Observation Date* (when the
   event happened), never the *Current Date* (today) — critical for habit
   entries that must not rot.
4. **Multi-signal retrieval fusion** (semantic + keyword + entity), applied
   even without a vector DB: for large files, do a trivial keyword + entity
   match + recency sort in Python before returning, rather than dumping a
   whole file.
5. **"Extract incidental facts, not just requests."** A request like "call
   Willem" is transient, but "Willem is a contact" is a persistent fact
   worth capturing as a side effect.
6. **"When in doubt, extract" + dedup downstream.** Prefer slightly-redundant
   extraction over missing information; let a separate curation pass clean
   up later. Two-stage: extract liberally in the daily pass, curate
   deliberately in a periodic pass.
7. **Entity extraction for retrieval boosting** (simplified): index entity
   names (people, books, stations) from markdown at write time so
   `readMemory` can find them fast via a simple Python inverted index.
8. **Procedural memory as a distinct type.** Treat "what the agent did"
   (calls made, errors, recoveries) as a separate memory type from "what the
   user is" (preferences/habits) — matches the PRD's existing behavior-log
   vs. habits split, with a clean explicit label.
9. **Observation Date vs Current Date separation** in the prompt structure —
   critical for a job that analyzes *yesterday's* log *today*.
10. **"No detail contamination from context."** Don't merge details from
    existing memories into a new extraction unless the new message
    explicitly references them (prevents e.g. fabricating "great meal at
    Olive Garden" when the user only said "great meal" and a prior memory
    happened to mention Olive Garden).

### Reusable prompts/rules (Apache 2.0)

1. **`ADDITIVE_EXTRACTION_PROMPT` (`mem0/configs/prompts.py`).** The single
   most detailed extraction prompt found across all five projects (~400
   lines). Directly reusable for a daily habit-analysis job. Key transplant
   sections:
   - "Contextually Rich, Not Atomic" with the oat-milk-latte
     transition example — habits should capture *transitions* ("switched
     from Trouw to NRC after exhausting it"), not isolated facts.
   - "Preserve Specific Details — Never Generalize Concrete Information" —
     proper nouns (book/station/contact names) are highest-value; never
     replace "Trouw" with "a newspaper."
   - "Meaning-Preserving" with worked examples ("didn't get to bed until 2
     AM" = late bedtime, not late wakeup) — guards against misreading
     elderly/casual speech.
   - "Temporally Grounded" — absolute dates, preserve exact durations.
   - Integrity Rules block: No Fabrication, No Implicit Attribute Inference,
     Correct Attribution, No Echo Extraction, No Within-Response
     Duplication, No Meta-Extraction, No Detail Contamination.
   - 12 worked examples, directly adaptable to Dutch/book/newspaper/radio
     context.
   - "Exhaustive Extraction Checklist" — explicit warning against "first
     topic dominance" (extracting only the first topic thoroughly and
     treating the rest as filler).
2. **`DEFAULT_UPDATE_MEMORY_PROMPT`** — the ADD/UPDATE/DELETE/NONE decision
   tree with worked examples; usable as the validation-logic spec for
   `setPreference`/`updateBookProgress`/`recordHabit` tools.
3. **`FACT_RETRIEVAL_PROMPT`** — the 7-type taxonomy of what to remember
   (Personal Preferences, Important Details, Plans/Intentions, Activity
   Preferences, Health/Wellness, Professional Details, Miscellaneous), maps
   onto Jaapje's memory file structure.
4. **`generate_additive_extraction_prompt()` builder pattern** — sectioned
   prompt assembly (`## Summary` / `## Last k Messages` / `## Recently
   Extracted Memories` / `## Existing Memories` / `## New Messages` / `##
   Observation Date` / `## Current Date` / `## Custom Instructions`). Clean
   template for the daily-analysis prompt builder.
5. **`use_input_language` block** — multilingual extraction rules: respond
   in the same language/script as the input, preserve proper nouns
   verbatim, handle mixed languages. Directly useful for Dutch output.
6. **`MEMORY_ANSWER_PROMPT`** — short prompt for answering from retrieved
   memories (with the caveat "don't say no info found, give a general
   response" — note: Jaapje should prefer Honcho's honest-abstention
   instead, per the anti-fabrication rule above).
7. **`PROCEDURAL_MEMORY_SYSTEM_PROMPT`** — a structured agent-action-logging
   template (Task Objective / Progress Status / numbered steps with
   Action/Result/Key Findings/Navigation History/Errors/Current Context).
   Overkill for daily use but a good template for `memory/agent_log.md`
   entries when debugging a tricky multi-step tool sequence.
8. **`AGENT_CONTEXT_SUFFIX`** — "frame memories from the agent's
   perspective" framing, reinforcing actor-tagging (see Honcho §1).

### Explicitly not worth taking
Vector-store/embeddings/reranker code; entity-extraction + integer-ID-mapping
implementation; the Neo4j graph store (removed anyway); the
telemetry/notices nag system; the `gpt-5-mini`/OpenAI defaults; the
dashboard/auth-wizard server.

---

## 3. Zep / Graphiti

### Overview

**Important structural note:** the open-source story has shifted. **Zep
Community Edition is deprecated** (code moved to `legacy/`, unsupported). The
`getzep/zep` GitHub repo (4.7k★) is now just examples/integrations for **Zep
Cloud** (managed, SOC2/HIPAA). The actual open-source engine is
**`getzep/graphiti`** (~24k★, Apache 2.0) — "Zep Cloud" = Graphiti + a
proprietary Context Graph Engine + scale/governance layered on top. For
self-hosting, you use Graphiti directly.

**Architecture (Graphiti):**
- Temporal context graph stored in Neo4j (default), FalkorDB, or Amazon
  Neptune/Kuzu.
- Three node/edge layers: **Episodic** (raw ingested messages = provenance),
  **Entity** (nodes with evolving summaries), **Community** (clustered
  summaries). Every derived fact traces back to a source episode.
- **Bitemporal model on every fact/edge:** `valid_at` (when the fact became
  true in the world), `invalid_at` (when it stopped being true), `created_at`
  (when Graphiti learned it), `expired_at`. **This is the standout idea of
  the whole research pass.**
- **Extraction pipeline:** `extract_message` extracts entity nodes +
  relationship facts in one pass; `resolve_edge` (dedupe) detects
  duplicates vs. contradictions against existing/candidate edges;
  contradictions **invalidate** the old edge (set `invalid_at`) rather than
  deleting it — history preserved. Node summaries incrementally synthesized
  (`summarize_pair`/`summarize_context`).
- **Retrieval:** hybrid fusion of cosine semantic + BM25 full-text +
  breadth-first graph traversal, reranked — **no LLM-in-the-loop reranking**
  at retrieval time (deterministic, ~155ms). Supports point-in-time queries.
- **Custom ontology:** developer-defined entity/edge types via Pydantic
  models. A default ontology ships: `User`, `Assistant`, `Preference`,
  `Location`, `Event`, `Object`, `Topic`, `Organization`, `Document`,
  `Resource` — with explicit classification-priority rules per type.

**Requirements:** graph DB + LLM with structured-output support
(OpenAI/Anthropic/Gemini) + embeddings. FastAPI server optional. MCP server
available.

**Benchmarks:** self-reported LoCoMo 94.7%, LongMemEval 90.2%, ~155ms
retrieval, ~5.7K tokens. **Independent measurement (vectorize.io) found only
63.8% on LongMemEval with GPT-4o** — a notable gap suggesting the headline
number assumes frontier models.

**Documented real-world problems:**
- Zep CE deprecation itself — the fully-open self-host path is no longer
  maintained; Graphiti is the maintained surface, but you manage the graph
  DB yourself.
- **Small-model fragility:** docs explicitly warn "Graphiti works best with
  LLM services that support Structured Output... Using other services may
  result in incorrect output schemas and ingestion failures. This is
  particularly problematic when using smaller models." The extraction
  prompts emit complex nested Pydantic schemas — brittle with weak/cheap
  models.
- **Neo4j operational burden** — a real-world writeup (Anyshift, infra
  knowledge graph at scale) documents that "the code that maintains
  relationships is more complex than all the extraction pipelines combined,"
  and that time-versioned nodes can explode in count at high snapshot
  frequency.
- Ingestion requires multiple sequential LLM calls per episode
  (extract → dedupe → summarize) — fine as an async background job, but not
  something to run synchronously on a voice turn.
- Deliberately **no LLM reranking at retrieval** (a design choice for
  determinism/speed) caps retrieval quality at what the fusion heuristics
  can find.

### Fit reasoning (why rejected)

- Requires a graph DB (Neo4j/FalkorDB/Neptune) alongside a Pi 4's
  single-process voice loop — a new DB to back up/tune/migrate, and Zep CE's
  deprecation makes the "fully open, fully self-hosted" path explicitly
  unsupported.
- Facts stored as bitemporal graph edges in Neo4j — opaque, not
  caregiver-editable — same US46/59 conflict as the others.
- **Small-model fragility is a specific deal-breaker for Jaapje's cost model**:
  the PRD wants a *cheap* non-Live model for the daily habit analysis, but
  Graphiti's extraction demands a frontier structured-output model on every
  ingestion step, and would need its own LLM provider (second data-egress
  path, complicating R8's single-Gemini-dependency assumption).
  Multi-call-per-episode ingestion is overkill for Jaapje's actual volume
  (a handful of behavior-log events/day, not an enterprise conversation
  stream).
- Independent benchmark (63.8%, closer to Mem0/Honcho territory) undercuts
  the headline accuracy claim.
- Untested on Dutch voice transcripts; brittle structured-output requirement
  makes this riskier than for other projects.
- The one thing Graphiti genuinely does better than the PRD's plan
  (explicit fact-validity windows) is borrowable *without* the graph DB (see
  below) — so adoption brings no net benefit over pilfering the idea.

### Good ideas to take inspiration from

1. **Bitemporal fact model — the single most valuable idea across all five
   projects.** Every fact carries `valid_at` / `invalid_at` / `created_at` /
   `expired_at`. Directly portable to markdown at near-zero cost, e.g. as
   inline metadata on `preferences.md`/`habits.md` entries:
   ```
   - default_newspaper: Trouw (valid_from: 2026-01-01, valid_to: -, source: explicit)
   - default_newspaper: NRC (valid_from: 2026-04-15, valid_to: -, source: habit auto-switch, supersedes: Trouw)
   ```
   Solves the PRD's stated tension between explicit preferences (override),
   observed habits, and runtime auto-switching, while giving a caregiver a
   readable history of *when and why* something changed.
2. **"Contradiction = invalidate, not delete."** Graphiti's `resolve_edge`
   never deletes a contradicted fact — it sets `invalid_at` and preserves
   the old fact as history. Cleaner than Mem0's DELETE and far cleaner than
   Honcho's polluted-conclusion problem. `setPreference` should invalidate
   the prior entry (set `valid_to`), not overwrite it in place.
3. **Explicit ontology with classification-priority rules.** The default
   ontology's `Preference` class states: "Prioritize this classification
   over ALL others except User and Assistant... Trigger patterns: 'I
   want/like/prefer/choose X', 'I don't want/dislike/avoid/reject Y', ...".
   Adapt to a Jaapje domain ontology (User, Jaapje-agent, Preference
   (overriding), Contact, Book, Newspaper, RadioStation, Habit (observed),
   Event) to remove ambiguity about which bucket a new observation belongs
   in.
4. **Episodic provenance layer kept separate from derived facts.** Graphiti
   never discards the raw episode; every derived fact traces back to it.
   Validates the PRD's own existing design (raw behavior log as the lossless
   layer; `habits.md`/`preferences.md` as derived) — never let the derived
   layer be the only copy.
5. **Deterministic retrieval, no LLM-in-the-loop reranking.** Reinforces
   that `readMemory` should be fast, deterministic Python (grep + entity
   match + recency sort), never an LLM call on the voice path. LLM reasoning
   belongs only in the background analysis job.
6. **"State facts directly, avoid filler communication verbs."** Prefer
   "John ordered pepperoni pizza" over "John mentioned that he ordered
   pizza." Applies directly to how `habits.md` entries should read — "User
   reads Trouw every morning," not "User mentioned reading Trouw."
7. **Per-entity evolving summaries (`summarize_pair`/`summarize_context`).**
   A rolling, incrementally-updated summary per entity, capped at a
   character limit — the prompt template for a Honcho-style generated
   `_profile_card.md` that merges old card + new observations.
8. **"Prefer direct speaker-to-target edges, don't fragment through
   scenery."** Keep the actual subject of a fact as the grammatical subject
   ("User reads Trouw in the morning," not "Morning routine includes
   Trouw") — more retrievable, clearer attribution.
9. **"Never mark facts with key differences as duplicates."** Facts
   differing in numeric values, dates, or key qualifiers are NOT duplicates
   even if topically similar — sharper version of the Honcho
   confidence-counting idea; prevents one-off events from overwriting a
   stable pattern.
10. **Pydantic-typed ontology fed into the extraction prompt as guidance**
    (not just as a runtime schema) — feed the type/field descriptions into
    the analysis prompt so the model knows the target schema before it
    writes.
11. **Point-in-time / temporal-filter queries.** Support an optional `as_of`
    parameter on `readMemory` to answer "what was Jaapje's default newspaper
    last month?" by filtering bitemporal markdown entries — trivial to
    implement without a graph DB.

### Reusable prompts/rules (Apache 2.0)

1. **`resolve_edge` contradiction-vs-duplicate logic
   (`prompts/dedupe_edges.py`).** The cleanest dedup prompt of all five
   projects: separates *duplicates* (identical info → drop) from
   *contradictions* (same relationship, updated value → invalidate old) from
   *distinct events* (different day → keep both). Worked examples ("Alice
   joined Acme 2020" vs. "Alice senior engineer" = contradiction NOT
   duplicate; "Bob ran 5mi Tuesday" vs. "Bob ran 3mi Wednesday" = neither).
   The "duplicate AND contradicted can both be true" nuance is valuable.
   Directly reusable as decision logic for preference/habit update tools.
2. **`extract_message` entity+fact extraction rules
   (`prompts/extract_nodes_and_edges.py`).** Dense, hard-won rules:
   - ENTITY RULES with negative examples — don't extract clock times,
     quantities, recipe amounts, imperative advice, quoted slogans as
     entities; they belong in fact text.
   - FACT RULES — facts must be self-contained, use entity names not
     pronouns, preserve specific details.
   - "Extract facts from EVERY episode, not just the meatiest one" — same
     first-topic-dominance warning as Mem0, independently arrived at.
   - OUTPUT DISCIPLINE — "fact field is one self-contained sentence. NEVER
     include reasoning, hedging ('appears to', 'suggests'), parenthetical
     commentary."
   - A full block of NEGATIVE EXAMPLES (A–G) showing concrete before/after
     of what not to extract — highest-leverage part for adapting to Dutch
     book/newspaper context.
3. **`snippets.py` `summary_instructions`.** 10-point summary-style guide:
   state facts directly, preserve names/dates/counts, prefer compact
   factual sentences, avoid filler verbs ("mentioned/described/stated/
   reported/noted/discussed/referenced/indicated"), begin with the entity
   name not "The/A/This." BAD/GOOD example pair worth keeping verbatim.
4. **`default_ontology.py` (`getzep/zep/ontology`).** Pydantic entity-type
   definitions with classification priority rules and trigger patterns
   (the `Preference` class especially). Ready-made spec for classifying an
   observation as Preference vs. Habit.
5. **`summarize_pair` / `summarize_context` (`prompts/summarize_nodes.py`).**
   Incremental entity-summary merge prompts — template for regenerating a
   `_profile_card.md`.
6. **`query_expansion` + `qa_prompt` (`prompts/eval.py`).** Query-rephrasing
   pattern ("Bob is asking Alice a question — rephrase into a simpler
   third-person question about Alice") for turning a user's question into a
   memory-retrieval query, and a first-person synthesis template ("You are
   Alice, answer from first-person using these entity summaries and facts")
   for answering grounded in retrieved facts.
7. **The bitemporal `EntityEdge` schema (`edges.py`)** — not a prompt, but
   the data model (`valid_at`/`invalid_at`/`created_at`/`expired_at`) to
   adopt for `preferences.md`/`habits.md` entries, plus the
   invalidate-on-contradiction update rule.
8. **`search_config_recipes.py` — named "search recipes."** Concept of
   prebuilt, named retrieval modes (e.g. "exact entity lookup," "recent
   habits," "all preferences") rather than one generic search, for
   predictable `readMemory` behavior.

### Explicitly not worth taking
Neo4j/Cypher driver layer, graph queries, migrations; community-detection/
clustering; multi-backend graph-DB abstraction; the structured-output
Pydantic response schemas as hard requirements (too brittle for cheap
models — use as prompt guidance, validate leniently in Python); the
deprecated Zep CE code; Zep Cloud SDK/integrations.

---

## 4. Letta (formerly MemGPT)

### Overview

Open-source (Apache 2.0), 23.5k★. **A full agent runtime/platform for
stateful LLM agents — not just a memory layer.** Built on the MemGPT research
paper ("LLM as Operating System"). Two deployment modes: **Letta API**
(managed cloud or self-hosted server, agents run *inside* Letta) and **Letta
Code** (a CLI coding agent with a git-backed memory filesystem, "MemFS").

**Core architectural idea — self-editing memory via an OS-like hierarchy:**
- **Core memory** (in-context, "RAM"): labeled memory *blocks* (`persona`,
  `human`, custom blocks), each with description + value + size limit,
  always in the system prompt, editable by the agent.
- **Recall memory** (out-of-context, "disk cache"): full conversation
  history, searchable via `conversation_search` (keyword/semantic, date-range
  filters).
- **Archival memory** (out-of-context, "cold storage"): agent-managed
  knowledge DB (vector store), inserted/searched via tools.
- **Files/directories (Letta Code):** a git-backed markdown filesystem
  (`MemFS`), cloned locally; the agent edits files with bash tools and
  commits to save. `/init`, `/remember`, `/doctor` commands. Full version
  history via git.

**Self-editing loop (MemGPT-style):** the LLM decides what's important and
calls memory tools — `core_memory_append`, `core_memory_replace`,
`memory_replace` (precise str_replace, Anthropic-computer-use style),
`rethink_memory` (rewrite a whole block), `memory_create`/`memory_delete`,
`archival_memory_insert/search`, `conversation_search`. Inner monologue
(private reasoning) precedes tool calls. **Heartbeats**
(`request_heartbeat=true`) let the agent chain tool calls without new user
input and auto-recover from tool failures.

**Sleep-time compute (headline newer feature):** Letta creates *two* agents —
a **primary agent** (no memory-edit tools; only chats + searches external
memory) and a background **sleep-time agent** (has the memory-edit tools;
manages the primary's in-context blocks). Memory management happens
*asynchronously*, off the conversation path → no double-LLM latency, and
cleaner memories over time because the sleep-time agent can
reorganize/defragment rather than only incrementally append. Cron "dreaming"
events trigger reorganization.

**Persistence:** all agent state (messages, memory blocks, tools) persisted
to Postgres by default (alembic migrations). Letta Code pushes commits to
cloud for full version history. **ADE (Agent Development Environment)** is a
visual memory-block debugger.

**Requirements:** Postgres + (for archival/recall) a vector store + a
strong-tool-calling LLM + embeddings. Docs recommend Opus 4.5/GPT-5.2 for
best performance.

**Documented real-world issues:**
- **Self-editing reliability gap:** "memory quality depends entirely on the
  model's judgment. If the model fails to call the save tool, the memory is
  lost forever... If it writes a poorly structured entry, retrieval
  suffers."
- **Inference cost:** every memory operation requires the agent to reason +
  tool-call, so "token overhead for simply remembering facts is
  significantly higher than passive extraction systems."
- **Framework lock-in:** agents must run inside Letta; adopting it for an
  existing app means a full architectural rewrite.
- **Production-readiness caveats:** "broad scope (desktop app, ADE, multiple
  models) means its core memory reliability can sometimes feel less
  production-ready than focused, single-purpose memory APIs."
- Self-editing quality scales with model capability — the sleep-time
  prompt's own instructions (e.g. "don't write 'today', write specific
  dates") are a tell that it needs a strong instruction-following model.

### Fit reasoning (why rejected)

- **It's a full agent runtime, not a memory layer — maximal lock-in.**
  Letta agents must run *inside* Letta. Jaapje's entire architecture
  (single-process Python, Gemini Live orchestration, AudioHAL, ToolRegistry,
  wake word, ADB phone control) would have to run inside Letta's agent loop
  or call it as an external service — the opposite of the PRD's
  "inject dependencies via constructor, keep it single-process" design.
- Plain Letta API stores memory in opaque Postgres. Letta Code's git-backed
  markdown is the closest match of any of the five projects to US46/59's
  spirit, but its tooling (`/init`, bash, `run_code`) targets a developer
  editing a code repo, not a caregiver editing `preferences.md` via a web
  panel.
- **Self-editing reliability is the wrong failure mode for this user:** if
  Gemini forgets to call `core_memory_append` when the user says "remember
  that Willem is my son," the fact is *silently lost*. The PRD deliberately
  chose validated domain-specific tools ("no generic `writeMemory`" — to
  prevent hallucinated-tool-call corruption) precisely to avoid this failure
  mode, which is non-deterministic *per turn* (worse than a periodic
  curation-quality issue).
- Synchronous self-editing happens *during* conversation — the agent reasons
  "should I save this?" and tool-calls before replying, adding a round-trip
  the PRD's <2s wake-to-response target can't afford. (Letta's own
  sleep-time feature exists precisely because the synchronous model was
  wrong for latency — this is itself supporting evidence against adopting
  the synchronous variant.)
- Frontier-model dependency (Opus 4.5/GPT-5.2 recommended) clashes with the
  PRD's cheap-model constraint for the daily analysis call.
- Heavy infra (Postgres + vector store + ADE + server) on a Pi 4.
- Untested on Dutch voice.

**Note:** Letta is philosophically the *closest match* of all five projects
to the PRD's existing design (memory blocks ≈ seeded markdown summary;
sleep-time agent ≈ the daily habits job; self-editing tools ≈ generic
version of the domain tools; git-backed MemFS ≈ `memory/*.md` +
caregiver panel) — but the worst to literally adopt, because adoption means
replacing Jaapje's brain, not augmenting its memory.

### Good ideas to take inspiration from

1. **Sleep-time compute — the single best idea sourced from Letta, and one
   of the best across all five projects.** A background agent that owns all
   memory editing, decoupled from the conversational agent. Refinements over
   the PRD's plain daily-analysis job:
   - The primary (voice) agent has **no memory-edit tools** — only reads
     seeded memory and can search external memory. All writes happen in the
     background. Eliminates per-turn latency *and* per-turn hallucination
     risk.
   - The sleep-time agent can **defragment/reorganize**, not just append —
     the antidote to Honcho's pollution and Mem0's ADD-only bloat.
   - A **cron "dreaming" event** proactively triggers reorganization — maps
     to a monthly `rethink` pass over `habits.md`/`preferences.md`, distinct
     from the daily append-only pass.
2. **The `rethink_memory` tool (whole-block rewrite vs. narrow edits).**
   Two edit granularities: *narrow* (`memory_replace`, precise str_replace)
   and *broad* (`rethink_memory`, rewrite the entire block as a clean,
   integrated whole). Add a `rethinkMemory(file)` capability to the monthly
   background job, distinct from the daily narrow-edit tools.
3. **Read-only vs. read-write memory blocks.** Some memory is agent-writable
   (`habits.md` via analysis); some is explicit-instruction-only
   (`preferences.md` via `setPreference`) and should never be silently
   rewritten by the habit analyzer — directly enforces "preferences override
   habits."
4. **"Be precise with dates, don't write 'today'/'recently' — memory is
   persisted indefinitely."** Hard rule for any memory-writer agent, not
   just an extractor.
5. **Git-backed markdown memory filesystem (MemFS).** The natural upgrade
   path for `memory/*.md`: make `memory/` a git repo so every edit is
   committed. Gives the caregiver admin panel free history/rollback
   ("Jaapje used to prefer Trouw — when did it change to NRC?"), and a git
   commit effectively *implements* Zep's bitemporal model in plain files
   with no graph DB.
6. **Memory stats / "what's in external memory" awareness.** A small
   system-prompt section stating counts ("contacts: 12, books in progress:
   2, habits logged: 47 days") so the agent knows whether calling
   `readMemory("contacts")` is worth it — reduces pointless tool calls.
7. **Heartbeat-based tool chaining + auto-recovery.** On tool failure,
   auto-feed the error back to the agent as a tool result and let it choose
   an alternative rather than dead-ending — aligns with the PRD's R8 "handle
   the error gracefully, offer alternatives" philosophy.
8. **`/doctor` memory audit command.** A manually-triggered admin-panel
   action that runs a one-off LLM pass over all memory files to flag
   contradictions, staleness, and redundancy — a manual trigger of what the
   monthly `rethink` job does automatically; useful for the weekly caregiver
   visit.
9. **"Not every observation warrants a memory edit, be selective but aim for
   high recall."** A calibrated recall/precision policy directly relevant
   to preventing the Mem0-#4573 junk-accumulation failure mode.
10. **Persona/human as first-class, separately-labeled memory blocks.**
    Explicit separation of "who I am" (`persona`/agent behavior notes) from
    "what I know about the world" (`human`/user profile) — clean model for
    `memory/persona.md` vs. a generated user-profile card.
11. **Inner monologue before action.** Encouraging a private "think" step
    (in Dutch) before tool calls reduces hallucinated/malformed tool calls —
    a soft guardrail complementing hard validation in the domain tools.
12. **Multi-step editing with an explicit "finish" signal.** Prevents
    unterminated edit loops in a background `rethink` job.

### Reusable prompts/rules (Apache 2.0)

1. **`voice_chat.py` system prompt.** The single most directly Jaapje-ready
   asset found across all five projects — a low-latency voice-assistant
   system prompt:
   - Priority ordering ("Be fast & speakable" first).
   - "Always finish with terminal punctuation... avoid formatting that
     cannot be easily vocalized" — TTS-readability rules.
   - "Conversation history is truncated for speed — assume older turns are
     not available" — matches Jaapje's fresh-session model exactly.
   - **Emergency-recall gating:** call `search_memory` *only* when BOTH (a)
     the user clearly references info the agent should already know, and
     (b) that info is absent from visible context + core memory. "Never
     invoke for convenience, speculation, or minor details — it is
     comparatively expensive." This is the exact policy Jaapje's
     `readMemory()` needs.
   - Anti-reveal rules ("do not mention 'system prompt', 'pipeline', or
     internal tooling").
2. **`sleeptime_v2.py` system prompt.** Directly reusable as the spec for a
   daily/monthly analysis job: "make sure the memory blocks are
   comprehensive, readable, and up to date"; the narrow-vs-broad dual-edit
   principle; the absolute-date rule; "continue editing until... then call
   a tool to finish" (multi-step with finish signal); "be selective... but
   also aim for high recall"; and the line-number-viewing-but-not-editing
   trick for precise markdown edits.
3. **`voice_sleeptime.py` two-phase prompt (archive → rethink).** A concrete
   two-phase background job: (1) segment older transcript into topical
   chunks with a "context: a blurb explaining why this chunk matters" field
   attached to each; (2) rewrite the user memory block integrating the
   entire conversation, per a refinement-principles block (Integrate /
   Update / Organize / Infer Sensibly / Be Precise / Be Comprehensive &
   Concise). Adapts to: (1) daily job extracts habit-relevant chunks from
   the behavior log with reasons attached, (2) `rethink`s `habits.md`.
4. **`rethink_memory` docstring.** Precise contract for a whole-block
   rewrite: "new_memory should contain all current information from the
   block that is not outdated or inconsistent, integrating any new
   information... If there is no new information, then this should be the
   same as the content in the source block." The explicit no-op permission
   prevents forced churn — worth copying verbatim as the spec for a
   `rethinkMemory(file)` tool.
5. **`memory_replace` docstring + edit logic (`function_sets/base.py`).**
   The Anthropic-computer-use-style precise edit ("old_string must match
   exactly including whitespace... to delete, use empty string") plus
   implementation safety checks (errors if `old_string` not found / not
   unique). Safety spec for a `replaceMemoryLine(file, old, new)` tool —
   safer than a generic file overwrite.
6. **`summarizer_prompt.py` (gpt_summarize).** First-person-from-the-AI
   conversation summarizer under a strict word limit, distinguishing inner
   monologue vs. user-visible messages vs. tool/system events. Adapts to
   summarizing a prior Gemini Live session (before its 30s-ish timeout) into
   a short continuity note for the next session's seeded prompt.
7. **`memgpt_v2_chat.py` base_instructions block.** Useful transferable
   framings even though most is Letta-specific: the anti-redundant-tool-call
   rule ("never call tools to search up info already in an open file or
   memory block"), and "maintain only those files relevant to the user's
   current interaction" as a curation principle for which memory files to
   load.
8. **Persona examples (`personas/examples/`).** `sleeptime_memory_persona.txt`
   and `voice_memory_persona.txt` are concise role definitions for
   background memory agents, directly adaptable as the system prompt for
   Jaapje's analysis job. `sam.txt` demonstrates persona-with-example-
   dialogue for tone-setting.
9. **`core_memory_append`/`core_memory_replace` docstrings.** Minimal
   generic primitives (append-with-newline; exact-match-replace,
   delete-via-empty-string) — a useful generic fallback for memory files
   without a dedicated domain tool.

### Explicitly not worth taking
Letta server/Postgres/agent-runtime infra; the ADE frontend; `run_code`/
`web_search` builtins; the heartbeat mechanism's plumbing (take the
auto-recovery *concept*, not the event-loop implementation); MemGPT v1's
synchronous self-editing (explicitly inferior to sleep-time — use the
async/background model only); the "you are a real person, never say you're
an AI" persona framing (wrong for Jaapje, which should be honest about being
a device — relevant to R8's degradation messaging).

---

## 5. Hindsight (Vectorize)

### Overview

Open-source (**MIT** — most permissive license of the five), ~10–24k★,
released Dec 2025. Tagline: "agent memory that works like human memory" —
explicitly focused on agents that *learn*, not just remember. Co-authored/
research-validated with Virginia Tech and The Washington Post (arXiv
2512.12818).

**Architecture — biomimetic, three operations:**
- **`retain`** — push new memories. An LLM extracts facts, temporal data,
  entities, relationships; normalizes into canonical entities, time-series,
  and search indexes with metadata. Routes into either **World Facts**
  (objective facts: "Alice works at Google") or **Experiences** (the agent's
  own actions: "I recommended Python to Bob").
- **`recall`** — multi-strategy retrieval (**TEMPR**): four strategies run
  in parallel — semantic vector, BM25 keyword, graph traversal, temporal
  filtering — merged via Reciprocal Rank Fusion, then cross-encoder
  reranking, trimmed to a token budget. Sub-200ms, **no LLM in the retrieval
  loop**.
- **`reflect`** — deeper reasoning over memory; forms new connections. Tone/
  reasoning shaped by a **disposition** profile (skepticism, literalism,
  empathy + bias-strength). Can form/update **opinions** with confidence
  scores during reflection.

**Memory-type hierarchy (standout data model):**

| Type | What it stores |
|---|---|
| **Mental Model** | User-curated summaries for common queries (highest quality, manually maintained) |
| **Observation** | Auto-consolidated knowledge from facts — e.g. "User was a React enthusiast but has now switched to Vue" (captures history) |
| **World Fact** | Objective facts received |
| **Experience Fact** | The bank's own actions/interactions |

At reflect time, sources are checked in **explicit priority order: Mental
Models → Observations → Raw Facts.**

**Observation consolidation:** after `retain`, Hindsight automatically
consolidates related facts into observations — "deduplicated,
evidence-grounded beliefs the bank has built up across many memories," each
tracking `proof_count`, `occurred_start/end`, `source_memories`.

**Deployment:** **embedded PostgreSQL** — no external DB required, one
Docker command (the key differentiator vs. Zep's mandatory Neo4j). Or
external Postgres/Oracle AI DB, or Hindsight Cloud. Supports OpenAI/
Anthropic/Gemini/Groq/Ollama/lmstudio/Vertex. Python/TypeScript/Go/Rust
SDKs. MCP-first.

**Benchmarks:** 91.4% LongMemEval (independently validated at Gemini 3 Pro,
first system to break 90%); self-reported up to 94.6% on the Vectorize
homepage; independently reproduced at 91.4% elsewhere (ogham-mcp). Zep's own
comparison flags that Hindsight's 91.4% is measured at an **8,192-token
retrieval budget** — roughly 2× Zep's ~4,408 tokens for its 90.2% — so at
headline settings Hindsight costs roughly double the memory tokens fed to
the answer LLM per query, i.e. real added latency/cost at scale.

**Documented real-world profile:**
- Community-built projects on top (e.g. "agy" — turns local notes into
  portable memory using Hindsight's retain/recall/reflect primitives;
  independently arrived at a folder-scope design matching Hindsight's own
  roadmap).
- A "Memory Weave" discussion explicitly frames the inspectability
  trade-off: Hindsight is good at automated learning; a separate plain-
  markdown, git-tracked, human-editable layer is proposed as complementary
  for the "curated" tier, feeding *from* an automated Hindsight-like layer
  after human review.
- Reddit critique (from a competing markdown-based project's author):
  "Hindsight's structured separation of experiences vs facts vs
  observations is smart, but it trades off inspectability — you can't just
  open a file and read what your agent 'knows.'"
- Self-hosting simplicity is a recurring positive: "one Docker command,
  embedded PostgreSQL, MIT license, no external dependencies."
- Issues reported as ~90% bug-to-feature-request ratio — read by Vectorize
  as evidence of active community stress-testing at scale.

### Fit reasoning (why rejected)

- **Best-engineered of the five, and still rejected** — the closest any
  project came to viable adoption, but the same structural conflicts apply:
  - Storage is Postgres tables (facts, observations, entities, embeddings,
    mental models with version history) — still opaque, not
    caregiver-editable, still conflicts with US46/US59. The community's own
    Reddit critique makes this point independently.
  - `retain()` is still a generic, LLM-driven write — the exact mechanism
    the PRD's "no generic `writeMemory`" rule exists to avoid, even though
    Hindsight's consolidation prompt is the best-designed of the five.
  - **Retrieval-token cost:** an 8,192-token retrieval budget per recall is
    incompatible with the PRD's voice-loop latency/cost target; the PRD's
    small seeded `memory.md` summary is the right tradeoff for voice, not a
    large per-turn retrieval.
  - Needs its own LLM for `retain`/`reflect`, a second provider/data-egress
    path, adding cost and complicating R8's single-Gemini-dependency
    degradation model.
  - TEMPR's four-parallel-retriever-plus-cross-encoder-reranking design is
    purpose-built for "millions of memories" — sledgehammer for Jaapje's
    actual scale (dozens of preferences, a daily behavior log).
  - `reflect`'s opinion-formation-with-confidence-scores and tunable
    disposition are misaligned with Jaapje's fixed gezellig personality and
    the PRD's preference for deterministic, validated-fact grounding over a
    vulnerable user's data.
  - Untested on Dutch voice; the reflect prompt's "show your reasoning"
    scaffolding assumes typed English queries.
  - The accuracy advantage (SOTA on LongMemEval) measures multi-session
    conversational recall at enterprise scale — it doesn't meaningfully
    transfer to Jaapje's narrow, already-deterministic memory needs
    (contacts, books, habits), so the complexity cost isn't justified by
    the accuracy gain.

### Good ideas to take inspiration from

1. **The 4-type memory hierarchy with explicit priority ordering — the
   cleanest conceptual frame found for Jaapje's memory files.** Direct
   mapping:
   - Mental Models (curated, highest priority) ≈ `preferences.md` +
     `persona.md`
   - Observations (auto-consolidated) ≈ `habits.md`
   - World Facts (raw structured facts) ≈ `contacts.md`, `books.md`,
     `newspapers.md`
   - Experience Facts (agent's own actions) ≈ `agent_log.md`

   The explicit priority rule at retrieval time ("Mental Models →
   Observations → Raw Facts") generalizes and formalizes the PRD's
   "preferences override habits" rule: when curated and observed data
   conflict, curated wins.
2. **"Prefer UPDATE over CREATE (when there is something to merge with)" +
   "one observation per distinct facet."** The cleanest merge-vs-duplicate
   policy of all five projects: if a new observation describes the same
   facet as an existing entry, UPDATE it (attach new evidence) rather than
   creating a near-duplicate; each entry tracks exactly one facet (a count,
   a named entity, a relationship) — never merge different facets. Directly
   prevents the Honcho/Mem0 pollution/bloat problem.
3. **"NO COMPUTATION: never calculate, derive, or adjust numeric values."**
   Sharp guardrail: if the user says "I have 2 dogs" then later "I have a
   dog named Rex," do NOT infer the count is now 3 — the analyzer doesn't
   know if Rex is one of the 2 or new. Directly applicable to any numeric
   habit tracking (pages read, radio minutes) — stronger and more specific
   than a general "no fabrication" rule.
4. **TEMPR's core principle: deterministic multi-signal fusion, no LLM in
   the retrieval loop.** Even though the full 4-retriever stack is overkill
   for Jaapje's scale, the *principle* reinforces the strongest cross-project
   finding: `readMemory` must be a fast, deterministic Python operation
   (grep + entity match + recency sort), never an LLM call on the voice
   path.
5. **State-change handling: "UPDATE concisely, preserve history, cascade to
   all affected observations."** When a fact changes state ("sold X",
   "moved to Y"), update the matching entry with dates, AND cascade to any
   other entry that references the same entity (e.g., a group/list entry
   containing it). Prevents stale cross-references between files — a subtle
   bug class the PRD's per-file tools could otherwise miss.
6. **Mission-as-priority-override.** A configurable `observations_mission`
   scopes what gets retained/tracked, and explicitly takes priority over
   the generic processing rules when they conflict. For Jaapje: give the
   habit-analysis job an explicit mission ("track daily routines, reading
   habits, radio listening, and notable events — not transient requests")
   to prevent it from recording every ephemeral utterance (the
   anti-Mem0-#4573 pattern).
7. **"MATCH BY ENTITY/FACET, NOT TOPIC."** Decide UPDATE vs. CREATE by
   matching the specific entity/facet, not general topic — prevents
   topical false-merges (a habit about "reading in the morning" shouldn't
   merge with "reading Trouw" just because both mention reading).
8. **"RESOLVE REFERENCES: when a new fact provides a concrete value for a
   vague placeholder in an existing observation, UPDATE to embed the
   resolved value"** rather than creating a duplicate — keeps entries
   specific over time without duplication.
9. **Disposition as explicit, tunable config** (skepticism/literalism/
   empathy + bias-strength) — even though opinion-formation itself is
   misaligned for Jaapje, the pattern of an explicit, structured behavioral
   trait config (rather than scattered prompt text) is a cleaner model than
   the PRD's current loose `personality.txt`.
10. **Capacity constraint + "be very conservative with deletes."** Accept a
    capacity note and only delete when an entry is restated identically or
    truly meaningless — prefer UPDATE/merge over DELETE, preserving history.
    Combines with Letta's `rethink` and Zep's invalidate-don't-delete.
11. **Per-folder/per-scope memory banks (from the "agy" community project).**
    Folders map to recall scope. For Jaapje this reinforces that
    `readMemory(topic)` should scope to the relevant file(s) rather than
    searching all memory indiscriminately.
12. **Freshness-aware hierarchical retrieval (`is_stale` flag).** Mental
    models/observations carry an `is_stale` flag; if stale, the agent must
    verify against raw facts before trusting a higher-tier summary. For
    Jaapje: a generated `_profile_card.md` could carry a generated-date, and
    the agent should fall back to the underlying files if the card is older
    than N days.

### Reusable prompts/rules (MIT)

1. **The consolidation prompt (`engine/consolidation/prompts.py`) — the
   single best synthesis/merge prompt found across all five projects.**
   ~250 lines of densely-hardened rules, directly reusable for a monthly
   `rethink`/observation-consolidation pass over `habits.md`. Key sections:
   - **PROCESSING RULES (1–9)** — the complete merge policy: prefer-update-
     over-create, one-observation-per-facet, match-by-entity-not-topic,
     state-change-update-concisely, cascade-to-all-affected,
     resolve-references, preserve-history, NO COMPUTATION,
     keep-distinct-topics-distinct. This block essentially *is* the spec
     for maintaining `habits.md`.
   - **DECISION GUIDE** — 4-bullet decision tree (same canonical event →
     UPDATE; new durable knowledge with no match → CREATE; cross-reference
     facts within the batch; purely ephemeral → omit unless mission targets
     it).
   - **OUTPUT FORMAT with worked examples** — the "Alice sold her Honda
     Civic" state-change example and the "Donald/Athena sovereignty"
     recurring-claim-merge example.
   - **"AT MOST ONE UPDATE PER `observation_id`"** — prevents silent
     overwrites when multiple new facts update the same entry in one batch.
   - **"reason: REQUIRED on every create/update/delete"**, with the
     instruction that a CREATE must state which existing entries were
     considered and why none matched — forces justification (anti-
     hallucination guardrail) and produces a caregiver-reviewable audit
     trail.
   - The **mission-lives-in-the-user-message, rules-live-in-a-cached-
     system-prefix** split, specifically to keep the system prefix
     bank-agnostic so one cached prompt prefix serves every configuration —
     a real Gemini-context-cache optimization pattern directly applicable
     to Jaapje (pre-warmed sessions + a cheap daily analysis call).
2. **The reflect prompt's "Showing Your Reasoning" + "Conflicts and
   Ambiguity" blocks (`engine/reflect/prompts.py`) — the most rigorous
   temporal-reasoning discipline of the five projects.**
   - **Temporal supersession rule:** "When facts about the SAME facet
     conflict... the fact with the LATEST `mentioned_at` is authoritative.
     Later statements SUPERSEDE earlier ones. Do NOT average, sum, or favor
     an explicitly-dated fact over a more recent one." With a worked count
     example (three conflicting count-facts at T1<T2<T3 → current value is
     the T3 value, not an average). This operationalizes Zep's bitemporal
     model as an LLM-followable rule.
   - **Resolvable vs. unresolvable ambiguity distinction:** "RESOLVABLE
     conflict — temporal rule picks a winner, apply it. UNRESOLVABLE
     ambiguity — SAY SO. Name the conflicting facts. An honest 'the data is
     inconsistent about X' beats a confident wrong answer. Do NOT pick
     arbitrarily, average, or smooth over gaps." The strongest
     anti-hallucination stance found in any of the five projects' prompts —
     directly applicable to Jaapje answering a question where `habits.md`
     and `preferences.md` disagree.
   - **The 6-step "show your work" scaffolding**: (1) list relevant facts in
     `mentioned_at` order, (2) identify the authoritative fact under the
     temporal rule, (3) list candidate events to apply on top, (4)
     sanity-check each candidate event against the authoritative date with
     an explicit BEFORE/AFTER/KEEP/DROP line — "if BEFORE or EQUAL, DROP it:
     it is already reflected in the authoritative fact, and applying it
     again is double-counting. This is the single most common mistake — do
     not skip this step even if you feel confident," (5) show the
     arithmetic/derivation explicitly using only KEEP events, (6) if steps
     2–3 can't be done cleanly, stop and surface as unresolvable ambiguity
     rather than fabricating a derivation.
   - **Anti-hallucination opener:** "CRITICAL: You MUST ONLY use
     information from retrieved tool results. NEVER make up names, people,
     events, or entities."
   - **Hierarchical retrieval strategy with mandatory fallback:** check
     Mental Models (try first) → Observations (second priority) → Raw Facts
     (ground truth, mandatory fallback if upper tiers return zero results)
     — "you MUST search before saying you don't have information," which
     prevents premature "I don't know" answers while still gating expensive
     searches.
   - **"Tool result ordering" warning:** retrieval results are sorted by
     semantic relevance, NOT by time; position tells you nothing about
     recency — for any temporal reasoning, ignore position and read the
     per-entry `mentioned_at`/`occurred_start`/`occurred_end` fields
     explicitly. Guards against a common LLM failure mode (assuming
     first-result = most-recent).
3. **Directives-as-mandatory-hard-rules pattern
   (`build_directives_section` / `build_directives_reminder`).** Directives
   are injected twice — once at the top ("## DIRECTIVES (MANDATORY)...
   NEVER violate these, even if other context suggests otherwise") and
   again at the bottom ("## REMINDER: MANDATORY DIRECTIVES... Your response
   will be REJECTED if it violates any directive above"). Also instructs
   the model not to narrate compliance ("do NOT explain or justify how you
   handled directives... just follow them silently"). Strong pattern for
   Jaapje's own hard rules (e.g., "never disclose you're an AI in a
   confusing way," "always offer an alternative when a tool fails").
4. **The disposition/mission/bank-profile configuration model.** A
   structured per-bank config of `name`, `mission`, and `disposition`
   (skepticism/literalism/empathy/bias-strength) fed directly into the
   reflect prompt — a cleaner, more structured alternative to the PRD's
   current loose `personality.txt` + scattered prompt modules, even without
   adopting the opinion-formation behavior itself.
5. **`output_language_directive` / the LANGUAGE RULE.** "Detect the
   language of the user's question and respond in that SAME language... The
   DIRECTIVES section has HIGHER PRIORITY than this rule — if a directive
   specifies a language, follow the directive." Combined with a parameter
   that forces observation/output text into a fixed language regardless of
   input language. Reinforces Mem0's `use_input_language` idea with an
   explicit directive-priority nuance — directly useful for forcing Dutch
   output.
6. **Mental-model version history.** Hindsight's schema tracks version
   history on mental models (seen in migration filenames). A middle ground
   between plain overwrite and full git history: a generated
   `_profile_card.md` could carry a version/date header with old versions
   archived, even without adopting full git (Letta's MemFS remains
   preferable for full inspectability).
7. **`proof_count` / `source_memories` provenance fields.** Every
   observation carries the count of supporting facts and a list of source
   facts with dates. For `habits.md`: each entry could carry a confidence/
   observation-count (the Honcho idea) plus the source behavior-log event
   IDs (the Graphiti/Zep provenance idea) — e.g. "reads Trouw every morning
   (observed 14× since 2026-03-01, sources: log-2026-03-01, ...)" — giving a
   caregiver full auditability in one markdown-friendly format that
   combines ideas from three of the five projects.

### Explicitly not worth taking
The embedded-Postgres storage layer, entity/graph/time-series tables,
alembic migrations; the full TEMPR 4-retriever + cross-encoder-reranking
implementation (concept is useful, implementation is overkill at Jaapje's
scale); the disposition/opinion-formation system with confidence-scored
opinions (misaligned with Jaapje's fixed personality and deterministic-
grounding preference); the full reflect agent's tool-calling loop
(`search_mental_models` → `search_observations` → `recall`) — Jaapje's
`readMemory` should be simpler and synchronous; Hindsight Cloud/control-
plane/helm charts; the experience-facts-via-LLM-extraction pathway (a
simpler, non-LLM `agent_log.md` suffices).

---

## Cross-project convergence summary

Across all five independently-designed systems, the same ideas recur —
strong signal that these are the right primitives regardless of
implementation, and that the PRD's existing design (markdown files,
validated domain tools, periodic habit analysis, preferences-override-
habits) already anticipates most of them:

1. **Bitemporal / temporal-supersession fact handling.** Every project that
   deals with changing facts ends up needing "when did this become true,
   when did it stop, what's authoritative now" — most explicit in
   Graphiti's `valid_at`/`invalid_at` model, most rigorously operationalized
   in Hindsight's reflect-prompt temporal-supersession rule.
2. **Prefer update/merge over create, and be conservative about delete.**
   Mem0's ADD/UPDATE/DELETE/NONE taxonomy, Graphiti's invalidate-don't-
   delete, Letta's narrow-edit-vs-rethink split, and Hindsight's
   prefer-UPDATE-over-CREATE rule all converge on: don't create near-
   duplicates, don't destroy history, merge aggressively on the same
   canonical fact.
3. **Deterministic, non-LLM retrieval on the hot path.** Graphiti's
   "no LLM-in-the-loop reranking," Hindsight's TEMPR (LLM-free retrieval),
   and Letta's sleep-time split (no memory-edit tools on the primary agent)
   all point the same direction: keep the read/response path fast and
   deterministic; put LLM reasoning only in a background job.
4. **Background consolidation/reflection, decoupled from the conversation.**
   Honcho's dreamer, Mem0's (implicit) periodic re-extraction, Letta's
   sleep-time agent, and Hindsight's automatic observation consolidation are
   all the same idea: a background process that periodically cleans up and
   synthesizes memory, separate from the real-time interaction.
5. **A human-curated/authoritative tier above an auto-derived tier, with
   explicit priority.** Hindsight's Mental Models → Observations → Raw
   Facts ordering and Graphiti's ontology-priority rules both formalize what
   the PRD already states informally: explicit preferences override
   observed habits.
6. **Provenance / evidence-counting on every derived fact.** Honcho's
   confidence tiers by evidence count, Graphiti's episodic-provenance layer,
   and Hindsight's `proof_count`/`source_memories` all argue for attaching
   "how many times observed, from which raw events" to every derived
   memory entry — auditable and undoes the "who fabricated this" problem
   that sank Mem0 in production (issue #4573).
7. **Explicit mission/scoping to prevent junk accumulation.** Hindsight's
   `observations_mission` and Honcho's peer-card format caps both exist to
   stop an unconstrained extractor from recording everything indiscriminately
   — directly responsive to Mem0's real-world 97.8%-junk failure.
8. **Markdown/git for inspectability, where it was tried at all.** Only
   Letta Code (MemFS) and community projects built *on top of* these
   systems (e.g. "agy," "Memory Weave") actually deliver human-readable,
   editable memory — every core project's default storage is a database.
   This validates, rather than undermines, the PRD's own choice to keep
   `memory/*.md` as plain, caregiver-editable markdown as the source of
   truth, rather than adopting any of these systems' storage layers.

None of the five systems should be adopted wholesale. The PRD's existing
markdown + validated-tools + periodic-analysis architecture already reflects
the right shape; the value of this research is the prompt-level and
rule-level detail (cited above, per project) available to implement that
architecture's habit-analysis, consolidation, and `rethink` jobs well.
