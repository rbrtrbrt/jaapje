"""Does serving the admin panel disturb the voice audio path? (#54, ADR-0003)

Runs the real ``AudioHAL`` full-duplex callback on a simulated PortAudio
thread at the production 40 ms cadence (no audio hardware), with an asyncio
consumer draining capture and a feeder streaming 24 kHz "model" audio into
playback, while subprocess clients hammer the panel against a temporary
memory root. Compares three modes:

- ``baseline``: no panel;
- ``thread``: the shipped ``AdminPanel`` (stdlib server on its own thread);
- ``loop``: the rejected alternative, the same pages served and rendered on
  the event loop (what an asyncio framework such as aiohttp would do).

Reported per mode: simulated callback wake lateness and duration, event-loop
lag, capture drops/age and playback underruns from ``AudioHAL.health_snapshot``,
requests served and process CPU. Safe on the device: opens no audio device.

    uv run python scripts/admin_panel_load.py --seconds 20 --clients 2
"""

import argparse
import asyncio
import json
import math
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from google import genai

from jaapje import audio as audio_module
from jaapje.admin import AdminPanel
from jaapje.admin import _pages as pages
from jaapje.audio import AudioConfig, AudioHAL
from jaapje.habit_analysis import HabitAnalysis
from jaapje.health import RuntimeHealth
from jaapje.memory import MemoryStore, MemoryWorker

CALLBACK_SECONDS = 0.040
CLIENT = r"""
import json, sys, time, urllib.request
port, seconds = int(sys.argv[1]), float(sys.argv[2])
paths = ["/", "/memory"] + ["/memory/" + p for p in json.load(sys.stdin)]
deadline, served, i = time.monotonic() + seconds, 0, 0
while time.monotonic() < deadline:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{paths[i % len(paths)]}") as r:
        r.read()
    served, i = served + 1, i + 7
print(served)
"""


class RealtimeStream:
    """A PortAudio stream whose callback runs on its own thread every 40 ms."""

    def __init__(self, **kwargs: Any) -> None:
        self.callback = kwargs["stream_callback"]
        self.frames = kwargs["frames_per_buffer"]
        self.in_data = bytes(self.frames * kwargs["channels"] * 2)
        self.lateness_ms: list[float] = []
        self.duration_ms: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="simulated-portaudio")

    def start_stream(self) -> None:
        self._thread.start()

    def is_active(self) -> bool:
        return self._thread.is_alive()

    def stop_stream(self) -> None:
        self._stop.set()
        self._thread.join()

    def close(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        due = time.monotonic()
        while not self._stop.is_set():
            due += CALLBACK_SECONDS
            time.sleep(max(0.0, due - time.monotonic()))
            woke = time.monotonic()
            self.lateness_ms.append((woke - due) * 1000)
            self.callback(self.in_data, self.frames, {}, 0)
            self.duration_ms.append((time.monotonic() - woke) * 1000)


class SimulatedPyAudio:
    streams: list[RealtimeStream] = []

    def open(self, **kwargs: Any) -> RealtimeStream:
        stream = RealtimeStream(**kwargs)
        self.streams.append(stream)
        return stream

    def terminate(self) -> None:
        pass


def seed_memory(root: Path, records: int) -> list[str]:
    MemoryStore(root).initialize(datetime.now(UTC))
    paths: list[str] = []
    for number in range(records):
        name = f"{'_' if number % 10 == 0 else ''}Persoon {number:03d}.md"
        body = f"# Persoon {number}\n" + "".join(
            f"- note: regel {i} " + "x" * 60 + "\n" for i in range(20)
        )
        (root / "people" / name).write_text(body, encoding="utf-8")
        paths.append(f"people/{name}")
    (root / "notes" / "_Groot.md").write_text("# Groot\n" + "- text: " + "y" * 200_000 + "\n")
    return [*paths, "notes/_Groot.md", "person-attributes.md"]


async def serve_on_loop(
    snapshot: Callable[[], Mapping[str, object]], memory: MemoryWorker, analysis: HabitAnalysis
) -> asyncio.Server:
    """The rejected design: parse, read and render on the event loop."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            path = urlsplit(request.split(b" ", 2)[1].decode()).path
            if path == "/":
                html = pages.dashboard(snapshot(), analysis.snapshot(), await memory.habit_review())
            elif path == "/memory":
                html = pages.memory_index(await memory.admin_overview() or ())
            else:
                html = pages.record(await memory.read_raw(unquote(path.removeprefix("/memory/"))))
            body = html.encode()
            writer.write(
                b"HTTP/1.0 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


def summary(values: list[float]) -> dict[str, float]:
    if len(values) < 2:
        return {}
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": round(cuts[49], 2), "p99": round(cuts[98], 2), "max": round(max(values), 2)}


async def run_mode(mode: str, seconds: float, clients: int, records: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "memory"
        paths = seed_memory(root, records)
        SimulatedPyAudio.streams = []
        audio_module.pyaudio.PyAudio = SimulatedPyAudio
        hal = AudioHAL(AudioConfig())
        hal.set_input_device(0)
        hal.set_output_device(0)
        health = RuntimeHealth()
        memory = MemoryWorker(MemoryStore(root))
        # Learning disabled: the panel's analysis status without any Gemini client.
        analysis = HabitAnalysis(memory, None, genai.Client)

        def snapshot() -> Mapping[str, object]:
            return {
                **health.snapshot(),
                "audio": hal.health_snapshot(),
                "memory": memory.snapshot(),
            }

        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        lag_ms: list[float] = []

        async def drain_capture() -> None:
            while not stop.is_set():
                health.capture(await hal.receive_capture())

        async def feed_playback() -> None:
            chunk_samples = int(24_000 * CALLBACK_SECONDS)
            tone = b"".join(
                int(8000 * math.sin(2 * math.pi * 440 * i / 24_000)).to_bytes(
                    2, "little", signed=True
                )
                for i in range(chunk_samples)
            )
            due = loop.time()
            while not stop.is_set():
                hal.enqueue_audio(tone, 24_000)
                due += CALLBACK_SECONDS
                await asyncio.sleep(max(0.0, due - loop.time()))

        async def probe_lag() -> None:
            while not stop.is_set():
                started = loop.time()
                await asyncio.sleep(0.010)
                lag_ms.append((loop.time() - started - 0.010) * 1000)

        hal.start_input_stream()
        tasks = [asyncio.create_task(job()) for job in (drain_capture, feed_playback, probe_lag)]
        panel: AdminPanel | None = None
        server: asyncio.Server | None = None
        port = 0
        if mode == "thread":
            panel = AdminPanel(health, snapshot, memory, analysis=analysis, loop=loop)
            assert panel.start("lo", 0)
            port = panel.port
        elif mode == "loop":
            server = await serve_on_loop(snapshot, memory, analysis)
            port = server.sockets[0].getsockname()[1]
        await asyncio.sleep(1.0)  # settle and pass the playback prebuffer
        SimulatedPyAudio.streams[0].lateness_ms.clear()
        SimulatedPyAudio.streams[0].duration_ms.clear()
        lag_ms.clear()
        before = hal.health_snapshot()
        cpu = time.process_time()
        procs = [
            await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                CLIENT,
                str(port),
                str(seconds),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            for _ in range(clients if port else 0)
        ]
        outputs = await asyncio.gather(
            *(p.communicate(json.dumps([quote(path) for path in paths]).encode()) for p in procs)
        )
        if not procs:
            await asyncio.sleep(seconds)
        cpu = time.process_time() - cpu
        after = hal.health_snapshot()
        stream = SimulatedPyAudio.streams[0]
        result: dict[str, object] = {
            "mode": mode,
            "requests": sum(int(out.strip() or 0) for out, _ in outputs),
            "process_cpu_percent": round(100 * cpu / seconds, 1),
            "callback_lateness_ms": summary(stream.lateness_ms),
            "callback_duration_ms": summary(stream.duration_ms),
            "loop_lag_ms": summary(lag_ms),
            "capture_dropped": after["capture_dropped"] - before["capture_dropped"],
            "capture_max_age_ms": round(after["capture_max_age_ms"], 1),
            "playback_underruns": after["playback_underruns"] - before["playback_underruns"],
        }
        stop.set()
        if panel is not None:
            await panel.close()
        if server is not None:
            server.close()
        hal.shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await memory.close()
        return result


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--clients", type=int, default=2, help="concurrent hammering clients")
    parser.add_argument("--records", type=int, default=300)
    parser.add_argument("--modes", default="baseline,thread,loop")
    args = parser.parse_args()
    for mode in args.modes.split(","):
        print(
            json.dumps(await run_mode(mode, args.seconds, args.clients, args.records)), flush=True
        )


if __name__ == "__main__":
    asyncio.run(main())
