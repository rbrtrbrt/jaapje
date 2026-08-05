# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`AGENTS.md`** — its "Architecture" section is this repo's domain glossary and architecture doc combined. There is no separate `CONTEXT.md`; that content was folded into `AGENTS.md`.
- **`docs/adr/`** — read ADRs that touch the area you're about to work in.

## File structure

Single-context repo, with the domain doc folded into `AGENTS.md` rather than kept separate:

```
/
├── AGENTS.md      ← domain glossary + architecture (no separate CONTEXT.md)
├── configs/       ← device/model configuration applied by scripts/setup-pi.sh
├── docs/adr/      ← architectural decision records
├── providers/nrc/ ← standalone NRC Provider Binding: docs, module, tests
├── scripts/       ← provisioning and hardware-diagnostic entry points
├── src/
└── tests/         ← hermetic unit tests for src/jaapje
```

Note the two kinds of "test" in this repo: `tests/` holds hermetic pytest unit
tests, while `src/jaapje/test_*.py` are argparse-driven interactive harnesses
that talk to real hardware. `providers/nrc/tests/` holds that binding's own
contract tests.

## Use AGENTS.md's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `AGENTS.md`'s Architecture section (e.g. `AudioHAL`, `JaapjeAgent`, `ToolRegistry`, the wake word detector names). For the NRC binding, an **edition** is a newspaper issue, an **article** is an item within it, and **playback** retrieves an authenticated article-audio stream. Don't drift to synonyms the docs do not use.

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-XXXX (...) — but worth reopening because…_
