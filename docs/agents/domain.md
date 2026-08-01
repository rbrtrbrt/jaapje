# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`AGENTS.md`** — its "Architecture" section is this repo's domain glossary and architecture doc combined. There is no separate `CONTEXT.md`; that content was folded into `AGENTS.md`.
- **`docs/adr/`** — read ADRs that touch the area you're about to work in. This directory doesn't exist yet in this repo.

If `docs/adr/` doesn't exist, **proceed silently**. Don't flag its absence; don't suggest creating it upfront.

## File structure

Single-context repo, with the domain doc folded into `AGENTS.md` rather than kept separate:

```
/
├── AGENTS.md      ← domain glossary + architecture (no separate CONTEXT.md)
├── docs/adr/      ← not yet created
└── src/
```

## Use AGENTS.md's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `AGENTS.md`'s Architecture section (e.g. `AudioHAL`, `JaapjeAgent`, `ToolRegistry`, the wake word detector names). Don't drift to synonyms the doc doesn't use.

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-XXXX (...) — but worth reopening because…_

No ADRs exist yet, so this won't apply until `docs/adr/` is created.
