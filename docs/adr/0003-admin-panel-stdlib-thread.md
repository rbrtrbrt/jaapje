# Admin panel: stdlib HTTP server on its own threads, not an async framework

The admin panel (#54) runs inside the voice process (PRD: "same process as agent brain").
That process has two latency-critical paths: the PortAudio callback thread (every 40 ms,
publishing capture and rendering playback) and the asyncio event loop (draining capture,
running the barge-in gate, sending audio to Gemini Live, feeding playback). Both need the
GIL. Spike #13 asked which framework to use (FastAPI + htmx, Litestar or aiohttp) and
whether the panel should share the event loop, use a thread, or run as a separate process.

We serve the panel with the standard library's `http.server` (`ThreadingHTTPServer`), with
server-rendered HTML and no JavaScript. Each connection gets its own daemon thread (at most
16), but admitted requests are routed one at a time under a single lock. The routing thread
reads runtime health on the event loop (`run_coroutine_threadsafe`, which only builds a dict
there) and memory only through the existing `MemoryWorker`, so the panel has at most one
request's work in flight and takes at most one storage-queue slot. The Dashboard polls with
a 10-second meta refresh instead of using Server-Sent Events or WebSockets.

## Considered options

- **An async framework on the shared event loop** (aiohttp, or FastAPI/Litestar under
  uvicorn). Rejected. Request parsing and page rendering would run as coroutines on the
  loop that feeds Gemini, so a large page blocks capture draining and playback feeding for
  its whole render, not just one 5 ms GIL slice. These frameworks also add dependencies
  (uvicorn, starlette, pydantic and more) and resident memory on a Pi 4, for a panel with
  one user and a handful of pages.
- **A separate process.** Rejected for now. It removes GIL contention but needs IPC for
  health and a second, uncoordinated memory reader, against the PRD's single-process
  architecture ("same process as agent brain"). If a later Terminal or Logs screen proves
  heavy, that screen can move out of process.
- **A single serving thread (`HTTPServer`).** Rejected after review. It also bounds work to
  one request, but it is bound to the connection, not the request: browsers routinely
  pre-open a spare connection and send nothing on it (CPython gh-75820, why
  `python -m http.server` became threaded). That idle socket then holds the only thread
  until the 5 s read timeout, and a client that trickles bytes can hold it indefinitely.
  Per-connection threads with a routing lock keep the one-request bound without that stall.

## Measurements (2026-10-20)

`scripts/admin_panel_load.py` drives the real `AudioHAL` full-duplex callback from a
simulated PortAudio thread at 40 ms. An asyncio task drains capture and another streams
24 kHz tone into playback. Meanwhile subprocess clients request `/`, `/memory` and records
(300 people plus one 200 KB note) as fast as they can, which is about 1,000 times the load
of a person with the Dashboard open. Each mode ran for 20 s on the development Raspberry Pi
(4 cores, arm64). Sibling builds and tests were running at the same time (load average
4 to 11), so absolute numbers are pessimistic and the modes should be compared within a run.
All values are in ms.

| mode (clients) | req | callback lateness p50/p99/max | event-loop lag p50/p99/max | capture max age | drops | underruns |
|---|---|---|---|---|---|---|
| baseline, no panel | 0 | 2.3 / 14.5 / 29.2 | 1.2 / 11.9 / 25.9 | 16.1 | 0 | 0 |
| **thread** (2) | 1441 | 3.7 / 23.3 / 31.9 | 2.8 / 18.4 / 34.2 | 23.8 | 0 | 0 |
| loop (2) | 1227 | 3.7 / 25.4 / 67.7 | 4.7 / 23.5 / 47.8 | 32.1 | 0 | 0 |
| **thread** (4) | 1479 | 3.1 / 19.0 / 20.9 | 2.6 / 15.3 / 77.6 | 29.8 | 0 | 0 |
| loop (4) | 1412 | 6.0 / 33.2 / 47.9 | 7.1 / 34.9 / 61.8 | 55.6 | 0 | 0 |

A shorter, quieter 5 s run (2 clients) gave baseline callback p99 1.6 ms, thread 9.3 ms and
loop 8.9 ms, with loop lag maxima of 8.8, 14.7 and 17.5 ms. Under sustained saturation, the
loop mode roughly doubles event-loop lag and capture age and produces the worst callback
lateness. The thread mode stays within a few ms of baseline at the median and well under
the 40 ms callback period at p99. No mode dropped capture (the bridge holds 320 ms) or
underran playback (800 ms prebuffer). At realistic use, one page every 10 s, the panel's
cost is negligible. Saturated, it costs up to one core's worth of GIL time, which is the
residual risk.

The table above measured the original single-thread server. After the review change to
per-connection threads plus a routing lock, a re-run (20 s, 2 clients, load average 6 to 10)
gave baseline callback lateness 0.2 / 20.9 / 29.1 and loop lag 1.1 / 16.3 / 48.6, and the
thread mode 3.8 / 29.7 / 43.9 and 3.8 / 28.5 / 61.4 (816 requests). Both modes had 0 drops
and 0 underruns. The noisier machine widens both rows; the request work itself is unchanged,
since routing is still serialized.

## Consequences

- The panel adds no dependencies, and no panel code runs on the PortAudio thread or (beyond
  building the health dict) on the event loop.
- Simulated timing is not hardware evidence. The #54 acceptance still needs the device
  comparison in [admin panel verification](../admin-panel.md#verification): `capture_dropped`,
  `playback_underruns`, `capture_max_age_ms` and callback status flags with and without panel
  use during a live Gemini session, then `scripts/admin_panel_load.py` on the device.
- If hardware shows contention, first throttle the panel (for example, a minimum interval
  between requests). Move it out of process only if that fails.
- Later screens that stream (Logs) should keep to bounded polling under the routing lock,
  or justify a change to this decision.
