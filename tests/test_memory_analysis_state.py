import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jaapje.memory import AnalysisStatus, MemoryStore, MemoryWorker

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)


@pytest.mark.parametrize("outcome,failures", [("skipped_insufficient_evidence", 0), ("failed", 3)])
@pytest.mark.parametrize("loss", ["file", "directory"])
def test_missing_analysis_status_after_skip_or_failures_never_resets_history(
    tmp_path: Path, outcome: str, failures: int, loss: str,
) -> None:
    store = MemoryStore(tmp_path / "memory", tmp_path / "ops")
    assert store.initialize(NOW).status == "ok"
    status = AnalysisStatus(
        attempt_at=NOW, attempt_date=NOW.date(), scheduled_date=NOW.date(),
        attempt_cutoff=NOW.date(), covered_cutoff=NOW.date() if not failures else None,
        failure_streak=failures, outcome=outcome,
        failure_reason="extraction_failure" if failures else None,
    )
    assert store.write_analysis_state(status).status == "ok"
    assert store.read_analysis_state() == status
    (tmp_path / "ops" / "habit-analysis.md").unlink()
    if loss == "directory":
        for path in (tmp_path / "ops").iterdir():
            path.unlink()
        (tmp_path / "ops").rmdir()
    worker = MemoryWorker(store)

    async def scenario():
        try:
            return await worker.read_analysis_state()
        finally:
            await worker.close()

    assert asyncio.run(scenario()) is None
