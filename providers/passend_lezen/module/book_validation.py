"""One strict decoder per staged book; playback waits for individual files."""

from __future__ import annotations

import asyncio
import stat
import threading
from bisect import bisect_right
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from itertools import chain
from operator import itemgetter
from pathlib import Path

from .contracts import PLError
from .source_daisy import validate_mp3
from .source_models import PassendLezenError

_MESSAGES = {
    "decoder_unavailable": "De lokale audiodecoder is niet beschikbaar.",
    "decoder_timeout": "De audiocontrole duurde te lang.",
    "invalid_artifact": "Het volledige luisterboek is ongeldig of niet ondersteund.",
    "cancelled": "De audiocontrole is geannuleerd.",
}


def _directory_id(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError
    return info.st_dev, info.st_ino


def _file_id(path: Path) -> tuple[int, int, int, int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("unsafe audio file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _Files:
    """Pin the extracted files before the first decode, including later seek targets."""

    def __init__(self, directory: Path, ends: dict[str, float], cancel: threading.Event) -> None:
        self.directory = directory
        self._root = _directory_id(directory)
        self._cancel = cancel
        self._ids: dict[str, tuple[int, int, int, int, int]] = {}
        for name in ends:
            if cancel.is_set() or Path(name).name != name:
                raise OSError("invalid audio inventory")
            self._ids[name] = _file_id(directory / name)

    def _verify_directory(self) -> None:
        if _directory_id(self.directory) != self._root:
            raise OSError("audio directory changed")

    def _verify_file(self, name: str) -> None:
        if self._cancel.is_set() or _file_id(self.directory / name) != self._ids[name]:
            raise OSError("audio file changed")

    def verify(self, name: str) -> None:
        self._verify_directory()
        self._verify_file(name)

    def decode(self, name: str) -> float:
        self.verify(name)
        duration = validate_mp3(self.directory / name, cancel=self._cancel)
        self.verify(name)
        return duration

    def verify_all(self) -> None:
        self._verify_directory()
        for name in self._ids:
            self._verify_file(name)
        self._verify_directory()


class AudioValidation:
    """The preparation job drives validation; player waits never own decoder work."""

    def __init__(
        self,
        ends: dict[str, float],
        schedule: list[tuple[float, str]],
        *,
        checked: frozenset[str] = frozenset(),
    ) -> None:
        self._ends = ends
        self._schedule = schedule
        # A clip without an explicit end required a full decode to build the timeline.
        self._checked = set(checked)
        self._waiting: dict[asyncio.Event, str] = {}
        self._producer = asyncio.Lock()
        self._cancel = threading.Event()
        self._files: _Files | None = None
        self._failure: str | None = None

    def _notify(self) -> None:
        for event, target in self._waiting.items():
            if self._failure is not None or target in self._checked:
                event.set()

    def _stop(self, reason: str) -> str:
        if self._failure is None:
            self._failure = reason if reason in _MESSAGES else "invalid_artifact"
            self._cancel.set()
            self._notify()
        return self._failure

    def _fail(self, reason: str = "invalid_artifact") -> PLError:
        reason = self._stop(reason)
        return PLError("source_error", _MESSAGES[reason], reason=reason)

    def _require_active(self) -> None:
        if self._failure is not None:
            raise self._fail()

    async def _blocking[T, *Args](self, work: Callable[[*Args], T], *args: *Args) -> T:
        worker = asyncio.get_running_loop().run_in_executor(None, work, *args)
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Let the decoder kill and reap its child before staging can be discarded.
            self._stop("cancelled")
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait((worker,))
            worker.exception()
            raise

    @asynccontextmanager
    async def _session(self, directory: Path) -> AsyncGenerator[_Files]:
        async with self._producer:
            self._require_active()
            completed = False
            try:
                if self._files is None:
                    self._files = await self._blocking(_Files, directory, self._ends, self._cancel)
                    self._notify()
                if directory != self._files.directory:
                    raise self._fail()
                yield self._files
                self._require_active()
                completed = True
            except PassendLezenError as error:
                raise self._fail(error.reason) from None
            except OSError:
                raise self._fail() from None
            finally:
                # Also release pending seeks if the caller cancels during a progress update.
                if not completed:
                    self._stop("cancelled")

    async def _check(self, files: _Files, name: str) -> None:
        duration = await self._blocking(files.decode, name)
        self._require_active()
        if self._ends[name] > duration + 0.001:
            raise self._fail()
        self._checked.add(name)
        self._notify()

    async def check_first(self, directory: Path, seconds: float) -> None:
        """At a clip boundary only the following clip can supply the next sample."""
        async with self._session(directory) as files:
            index = bisect_right(self._schedule, seconds, key=itemgetter(0))
            if index == len(self._schedule):
                raise self._fail()
            name = self._schedule[index][1]
            if name in self._checked:
                await self._blocking(files.verify, name)
            else:
                await self._check(files, name)

    async def finish(self, directory: Path, progress: Callable[[int, int], None]) -> None:
        async with self._session(directory) as files:
            total = len(self._ends)
            progress(len(self._checked), total)
            for name in chain((name for _, name in self._schedule), self._ends):
                while name not in self._checked:
                    # Do not consume the scheduled file when a seek jumps the queue.
                    priority = next((n for n in self._waiting.values() if n not in self._checked), name)
                    await self._check(files, priority)
                    progress(len(self._checked), total)
            await self._blocking(files.verify_all)

    async def wait_for(self, filename: str) -> None:
        self._require_active()
        if filename not in self._ends:
            raise self._fail()
        if self._files is None or filename not in self._checked:
            event = asyncio.Event()
            self._waiting[event] = filename
            try:
                await event.wait()
            finally:
                del self._waiting[event]
            self._require_active()
        assert self._files is not None
        try:
            await asyncio.to_thread(self._files.verify, filename)
        except OSError:
            raise self._fail() from None
        self._require_active()
