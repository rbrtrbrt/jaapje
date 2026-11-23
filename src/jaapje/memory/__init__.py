"""Hand-editable Markdown memory (#31): the package's only public interface.

``MemoryStore`` owns synchronous file access under an explicitly configured
root and dispatches to one private module per domain (``_preferences``, ``_people``, ...);
``_index`` scans filenames into the discovery index and serves single-record
reads (``readMemory``); ``_context`` assembles every prompt section.
``MemoryWorker`` runs the store on one bounded daemon thread for the runtime.
Writes go only through the closed ``MemoryCommand`` union with trusted
``provenance.CallContext`` and return a structured ``MemoryResult``.
Progress is never a command: the host projects trusted provider snapshots
(``BookProgressSnapshot``/``EditionProgressSnapshot``, see ``_progress``)
through ``MemoryWorker.submit_progress`` and supplies ``CurrentProgress`` for
the per-connection summaries via ``MemoryWorker.set_progress_source``.
"""

from ._admin import ROOT_FILES, AdminDomain, AdminRecord, RawRecord
from ._admin_edit import AdminCommand, EditRecord, MarkLine, RenamePerson, ResetDomain, ResetRecord
from ._admin_lines import awaits_review
from ._analysis_state import AnalysisStatus, analysis_category
from ._habit_merge import MAX_TEXT as MAX_HABIT_TEXT
from ._habit_merge import (
    HabitObservation,
    HabitPlan,
    HabitSnapshot,
    HabitTarget,
    ProtectedLine,
    Rejection,
    SourceEvent,
    allocate_habit_ids,
    habit_line_ids,
    habit_protection_reason,
    habit_targets,
    merge_habits,
    protected_habit_lines,
    topic_revision,
)
from ._habit_publish import STATE_RECORD as HABIT_STATE_RECORD
from ._habit_publish import HabitPublication, HabitsUnreadable, load_observations
from ._habit_publish import changes as habit_plan_changes
from ._habits import HabitReview
from ._notes import AddNote, RemoveNote
from ._people import SetPersonFact
from ._preferences import PERSONALITY_MODES, PREFERENCE_KEYS, EffectivePreference, SetPreference
from ._progress import (
    PROGRESS_SCHEMA,
    ArticleProgress,
    BookProgressSnapshot,
    CurrentProgress,
    EditionProgressSnapshot,
    ProgressAnchor,
    ProgressSnapshot,
    ProjectionResult,
)
from ._results import JsonScalar, MemoryContext, MemoryResult, MemoryStatus
from ._store import MemoryCommand, MemoryStore
from ._worker import AnalysisWrite, MemoryWorker

__all__ = [
    "HABIT_STATE_RECORD",
    "MAX_HABIT_TEXT",
    "PERSONALITY_MODES",
    "PREFERENCE_KEYS",
    "PROGRESS_SCHEMA",
    "ROOT_FILES",
    "AdminDomain",
    "AdminCommand",
    "AnalysisStatus",
    "AnalysisWrite",
    "EditRecord",
    "MarkLine",
    "RenamePerson",
    "ResetDomain",
    "ResetRecord",
    "AdminRecord",
    "AddNote",
    "ArticleProgress",
    "BookProgressSnapshot",
    "CurrentProgress",
    "EditionProgressSnapshot",
    "EffectivePreference",
    "HabitsUnreadable",
    "HabitObservation",
    "HabitPlan",
    "HabitPublication",
    "HabitReview",
    "HabitSnapshot",
    "HabitTarget",
    "JsonScalar",
    "MemoryCommand",
    "MemoryContext",
    "MemoryResult",
    "MemoryStatus",
    "MemoryStore",
    "MemoryWorker",
    "RawRecord",
    "SetPersonFact",
    "RemoveNote",
    "SetPreference",
    "ProgressAnchor",
    "ProgressSnapshot",
    "ProjectionResult",
    "ProtectedLine",
    "Rejection",
    "SourceEvent",
    "allocate_habit_ids",
    "analysis_category",
    "awaits_review",
    "habit_line_ids",
    "habit_plan_changes",
    "habit_protection_reason",
    "habit_targets",
    "load_observations",
    "merge_habits",
    "protected_habit_lines",
    "topic_revision",
]
