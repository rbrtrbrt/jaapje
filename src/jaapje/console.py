"""Bounded terminal output; blocked pipes never own audio or process shutdown."""

import asyncio
import logging
import queue
import sys
import threading
import time
from typing import TextIO


class ConsoleSink(logging.Handler):
    def __init__(self, stream: TextIO | None = None, capacity: int = 256) -> None:
        super().__init__()
        self._stream = stream if stream is not None else sys.stderr
        self._queue: queue.Queue[str] = queue.Queue(capacity)
        self._closing = threading.Event()
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._dropped = 0
        self._failed = False
        self._timed_out = False
        self._thread = threading.Thread(target=self._work, name="jaapje-console", daemon=True)
        self._thread.start()

    def write(self, text: str) -> None:
        if self._closing.is_set():
            return
        try:
            self._queue.put_nowait(text[:8192])
        except queue.Full:
            with self._lock:
                self._dropped += 1

    def emit(self, record: logging.LogRecord) -> None:
        self.write(self.format(record))

    def _work(self) -> None:
        try:
            while not self._closing.is_set() or not self._queue.empty():
                try:
                    text = self._queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                self._stream.write(text + "\n")
                self._stream.flush()
        except Exception:
            with self._lock:
                self._failed = True
        finally:
            self._done.set()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "queued": self._queue.qsize(),
                "dropped": self._dropped,
                "failed": self._failed,
                "close_timed_out": self._timed_out,
                "closed": self._done.is_set(),
            }

    async def aclose(self, timeout: float = 2.0) -> bool:
        self._closing.set()
        deadline = time.monotonic() + timeout
        while not self._done.is_set():
            if time.monotonic() >= deadline:
                with self._lock:
                    self._timed_out = True
                return False
            await asyncio.sleep(0.01)
        return not self._failed
