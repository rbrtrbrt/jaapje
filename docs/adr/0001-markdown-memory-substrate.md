# Plain markdown as the memory substrate

Jaapje's persistent memory lives in hand-editable markdown files under `memory/`,
written only by validated domain-specific tools — not in any dedicated agent-memory
framework. Five open-source options (Honcho, Mem0, Zep/Graphiti, Letta, Hindsight)
were evaluated in depth and all were rejected: every one stores memory in an opaque
database a caregiver cannot open and edit, every one's core mechanism is an LLM
writing memory freely, and every one requires extra infrastructure (Postgres,
pgvector, Neo4j, or a full agent runtime) that is heavy for a single-user Raspberry
Pi whose first priority is a reliable voice loop.

## Considered Options

Full evaluation in [docs/agent-memory-oss-research.md](../agent-memory-oss-research.md).
Beyond the shared reasons above, each had specific disqualifiers: Honcho's documented
memory pollution with no clean wipe mechanism; Mem0's real-world 97.8%-junk
accumulation and fabricated-fact reports; Graphiti's Neo4j dependency; Letta's
synchronous self-edit on the response path; Hindsight's 8K-token retrieval budget.
None had been validated against Dutch ASR output from an elderly speaker.

The research also found strong convergence *in favour* of the design already chosen:
all five independently arrived at deterministic non-LLM retrieval on the hot path,
background consolidation decoupled from conversation, a human-authoritative tier
above an auto-derived one, and evidence-counting on derived facts. The value taken
from them is prompt- and rule-level detail, not their storage layers.

## Consequences

Memory cannot be queried semantically — reads are whole-file. This is acceptable
because the files are deliberately kept small (bounded merge logic, 7-day pruning of
newspaper state) and because a single user generates little data. If `books.md` ever
outgrows a whole-file read after some years, adding a query filter is a
backwards-compatible change.
