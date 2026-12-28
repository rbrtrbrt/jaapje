"""Bounded cleanup without handing blocking native calls to asyncio's executor."""

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Iterable

logger = logging.getLogger(__name__)

CLEANUP_TIMEOUT = 2.0


def _consume[T](task: asyncio.Future[T]) -> None:
    if not task.cancelled():
        task.exception()


async def bounded[T](operation: Awaitable[T], timeout: float = CLEANUP_TIMEOUT) -> T:
    """Unlike wait_for, do not wait indefinitely for cancellation acknowledgement."""
    task = asyncio.ensure_future(operation)
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
    except BaseException:
        task.cancel()
        task.add_done_callback(_consume)
        raise
    if not done:
        task.cancel()
        task.add_done_callback(_consume)
        raise TimeoutError("cleanup deadline exceeded")
    return task.result()


async def blocking[T](operation: Callable[[], T], timeout: float = CLEANUP_TIMEOUT) -> T:
    """A wedged native call cannot hold the event loop or executor shutdown open."""
    finished = threading.Event()
    results: list[T] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            results.append(operation())
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    threading.Thread(target=work, name="jaapje-cleanup", daemon=True).start()
    deadline = asyncio.get_running_loop().time() + timeout
    while not finished.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("native cleanup deadline exceeded")
        await asyncio.sleep(0.01)
    if errors:
        raise errors[0]
    return results[0]


class Cleanup:
    """Attempt independent stages and retain the original runtime exception."""

    def __init__(self) -> None:
        self.errors: list[Exception] = []

    async def run(self, stage: str, operation: Awaitable[object], *, timeout: float = 4.0) -> bool:
        try:
            await bounded(operation, timeout=timeout)
        except Exception as exc:
            logger.error("Cleanup failed: %s (%s)", stage, type(exc).__name__)
            exc.add_note(f"cleanup stage: {stage}")
            self.errors.append(exc)
            return False
        return True

    async def tasks(self, tasks: Iterable[asyncio.Task[object]]) -> None:
        # Already completed task errors belong to the supervisor, not cleanup.
        owned = tuple(task for task in tasks if not task.done())
        for task in owned:
            if not task.done():
                task.cancel()
        if not owned:
            return
        done, pending = await asyncio.wait(owned, timeout=CLEANUP_TIMEOUT)
        if pending:
            self.errors.append(TimeoutError("background task cancellation deadline exceeded"))
            for task in pending:
                task.add_done_callback(_consume)
        for task in done:
            if not task.cancelled():
                error = task.exception()
                if isinstance(error, Exception):
                    self.errors.append(error)

    def finish(self, primary: BaseException | None = None) -> None:
        if primary is not None:
            if self.errors:
                primary.add_note("Additional cleanup failures; see chained exception group")
                raise primary from ExceptionGroup("cleanup failures", self.errors)
            raise primary
        if self.errors:
            raise ExceptionGroup("cleanup failures", self.errors)
