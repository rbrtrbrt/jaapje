"""Hand-editable Markdown memory (#31): the package's only public interface.

``MemoryStore`` owns synchronous file access under an explicitly configured
root; ``MemoryWorker`` runs it on one bounded daemon thread for the runtime.
Writes go only through the closed ``MemoryCommand`` union and return a
structured ``MemoryResult``.
"""

from ._preferences import PERSONALITY_MODES, PREFERENCE_KEYS
from ._results import JsonScalar, MemoryContext, MemoryResult, MemoryStatus, WriteContext
from ._store import MemoryCommand, MemoryStore, SetPreference
from ._worker import MemoryWorker

__all__ = [
    "PERSONALITY_MODES",
    "PREFERENCE_KEYS",
    "JsonScalar",
    "MemoryCommand",
    "MemoryContext",
    "MemoryResult",
    "MemoryStatus",
    "MemoryStore",
    "MemoryWorker",
    "SetPreference",
    "WriteContext",
]
