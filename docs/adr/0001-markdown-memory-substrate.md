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

## Layout as built (#31, #42–#56)

The decision above is unchanged; the files it governs are per-domain directories under
the memory root (`--memory-root` / `JAAPJE_MEMORY_ROOT`, default the application's
gitignored `memory/`), not the earlier monolithic `people.md`, `books.md`,
`preferences.md`, `notes.md` and `habits.md`. No legacy single-file writer remains.

| Path | Only automated writer | Contents |
|---|---|---|
| `people/[_]Full name[_Alias…][_(relationship)].md` | `setPersonFact` | One person per file (the PRD's former contacts); facts stay inside, never in the name |
| `books/[_]<title>_<author>.md` | `updateBookProgress` | One book per file: `chapter`, `position_seconds`, `last_played_at` |
| `preferences/[_]<topic>.md` | `setPreference`, `setPersonality` | Fixed topics `defaults kranten boeken radio telefoon bediening`, all initially pinned |
| `notes/[_]<number> <topic>.md` | `addNote`, `removeNote` | One note per file with a never-reused number; created pinned |
| `habits/[_]<topic>.md` | nightly analysis only | Fixed topics `kranten boeken radio telefoon dagritme bediening`; `_dagritme`/`_bediening` initially pinned; previous text kept as `<file>.bak` |
| `person-attributes.md` | `setPersonFact` (append-only) | Attribute vocabulary with Dutch descriptions |
| `newspapers.md` | `setNewspaperProgress` | Read article IDs per edition, pruned to seven days |

Exactly one leading `_` pins a file: its whole body is seeded into every Gemini
connection. Every other record contributes only its filename to a deterministic
discovery index (person names, aliases and relationships are parsed from the filename)
and is read on demand, one record at a time, with `readMemory(file)`. Pinning controls
visibility, never authority. Filename fields are percent-encoded only for each domain's
reserved characters, so readable names, spaces and accents survive. Fixed topics keep
one identity across both pin variants; both present is a conflict, never merged.

Bookkeeping that is not memory (note-number reservations, rename intents, habit
identity/reset floors, nightly-analysis status) lives as Markdown in a separate
operational-state directory (`--memory-state-dir`, default `<memory root>/.state`),
outside discovery and never shown to the model. The editable extraction mission is
`habit-mission.txt` beside `personality.txt`.

## Consequences

Memory cannot be queried semantically — retrieval is deterministic file selection by
filename, and each read returns one whole record. This is acceptable because records
are small by construction (one person, book or note per file; bounded habit topics;
7-day pruning of newspaper state) and a single user generates little data. Selective
pinning keeps the session prompt bounded as records accumulate; the cost is an extra
model tool exchange when an unpinned record is needed, and whether the model makes that
lookup is a prompt-governed behaviour to verify live, not a programmatic guarantee.
