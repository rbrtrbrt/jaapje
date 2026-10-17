# Issue #33: assessment and stream-lifecycle research

The research and assessment below describe the pre-fix checkout. See **Implementation and verification (2026-10-17)** for the subsequent code changes and supervised live results.

Scope: upstream lifecycle evidence for the affected local `transplant-aec-poc` checkout at `4af0379d3f729f5d9b61f2a1c79209cbddd4ab92`, not a claim about deployed/default-branch behavior. No application callers were investigated in this slice; no audio initialization, device access, playback, Gemini calls, or reproduction runs were performed.

## Versions and evidence

- [`pyproject.toml`](../pyproject.toml#L10) requires `pyaudio>=0.2.14`; [`uv.lock`](../uv.lock#L496-L500) selects **0.2.14**. Installed distribution metadata also reports 0.2.14. The installed Python wrapper and the exact locked [PyAudio 0.2.14 source distribution][pyaudio-source] were read.
- `ldd` shows the installed extension uses system `libportaudio.so.2`; `dpkg-query` reports `libportaudio2` and `portaudio19-dev` **19.6.0-1.2+b3**. PortAudio is not pinned by the Python lock. The installed public header agrees with the relevant API contracts below. Backend implementation evidence uses upstream [19.6.0 release commit `396fe4b`][pa-front]; Debian patch-level equivalence and the actual runtime-selected host API were not established.

## Verified contracts and implementation facts

1. **PyAudio open auto-starts; native PortAudio open does not.** PyAudio's documented `start=True` default starts processing immediately. In 0.2.14, `PyAudio.Stream.__init__` calls `pa.open(...)` and then `pa.start_stream(...)` before returning; `PyAudio.open` registers the resulting wrapper only afterward. Callback-visible state must therefore exist before `open`, not merely before a later explicit `start_stream()`. `start=False` followed by explicit start is the alternative when publication must precede execution. Native `Pa_OpenStream`, in contrast, returns an inactive/stopped stream. [PyAudio reference][pyaudio-docs], [0.2.14 source: `src/pyaudio/__init__.py`][pyaudio-source], [PortAudio open contract][pa-api].

2. **Successful stop is a callback-quiescence boundary, not resource closure.** `Pa_StopStream` terminates processing and waits for pending audio buffers to play. In the upstream 19.6.0 ALSA callback implementation, `RealStop` terminates/joins the callback thread before successful return; `PaUnixThread_Terminate` uses `pthread_join`. Callbacks can still execute while stop is in progress. PyAudio releases the GIL around native stop and close, so retaining the GIL in the caller is not protection. Closing the stream is the separate operation that frees stream resources. [Stop/close contracts][pa-api], [ALSA `RealStop`][pa-alsa], [Unix join implementation][pa-unix], [PyAudio `stream_lifecycle.c` / `stream.c`][pyaudio-source], [PortAudio closing guidance][pa-close].

3. **`paComplete` is not `close()`.** PortAudio guarantees no further processing callbacks after a callback returns `paComplete` or `paAbort`; `paComplete` also allows generated output to finish playing. Nevertheless, callback completion leaves the stream *inactive but not stopped* in PortAudio's state model; stop is required before restarting, and close is still required to release resources. PyAudio's introductory wording that a short output buffer “automatically closes” must not be interpreted as native resource release: its C callback sets `paComplete`, not `Pa_CloseStream`. The Python wrapper's `_is_running` flag is not updated by callback completion, so a later `start_stream()` alone can return without restarting. [Callback/state contracts][pa-api], [restart guidance][pa-start-stop], [0.2.14 `stream_io.c`, `__init__.py`][pyaudio-source].

4. **Close can stop an active stream, but discards pending output.** `Pa_CloseStream` acts as abort for an active stream. The 19.6.0 frontend calls backend `Abort` when necessary, then `Close` on success; ALSA abort also joins the callback thread. Thus normal successful stop-then-close provides the intended synchronization and resource-release ordering. Stopping a full-duplex stream stops its shared input/output processing; it is not a directional microphone-only stop. [Close and stream contracts][pa-api], [frontend][pa-front], [ALSA][pa-alsa].

5. **A stop exception does not mean no cleanup occurred.** In PyAudio 0.2.14, `PyAudio_StopStream` accepts `paStreamIsStopped`; for other native errors it calls `PyAudioStream_Cleanup` before raising `IOError`. Cleanup calls `Pa_CloseStream`, clears the native pointer and callback, and is explicitly repeatable. However, the exception bypasses Python's `_is_running=False`; manager membership is removed only by the Python `Stream.close()` method. An explicit close attempt in `finally` remains appropriate even after stop raises. Do not claim every stop exception leaks a native stream. [0.2.14 `stream_lifecycle.c`, `stream.c`, `__init__.py`][pyaudio-source].

## Recommended ordering and limits

**Recommendation / application-level inference:** stopping and closing the full-duplex stream **before** closing or clearing the callback's `CaptureBridge` is sound on the normal successful teardown path. Preserve that bridge and all callback-visible state throughout both calls; callbacks already running or arriving during stop must remain valid. Close the bridge only after callback quiescence. For a new stream, initialize/bind its bridge before PyAudio's auto-starting `open`, or open with `start=False` and explicitly start after state publication.

If teardown is meant to preserve queued application playback, finish that drain **while the output callback still runs**, then stop/close the shared stream, then close the bridge. PortAudio's stop drains native pending audio, not an arbitrary application queue; close may discard native pending output. This ordering is an upstream-derived constraint, not an assessment of application shutdown callers. [Stop/close contracts][pa-api], [stop guidance][pa-start-stop].

**Failure-path limitation:** attempt `close()` in `finally` even if `stop_stream()` raises, and surface teardown errors rather than treating restart as safe. Neither a stop exception nor PyAudio `close()` returning is an unconditional hardware-error quiescence guarantee: PyAudio cleanup ignores the `Pa_CloseStream` return code, while the 19.6.0 frontend can skip backend `Close` if `IsStopped`/`Abort` fails, even removing the stream from PortAudio's open-stream list first. A second Python close then cannot recover the cleared native pointer. Where quiescence cannot be established, do not clear/invalidate callback state or pretend the audio subsystem is safely restartable. Exact host/device failure behavior remains uncertain and was not exercised. [PyAudio cleanup][pyaudio-source], [19.6.0 frontend `Pa_CloseStream`][pa-front].

## Local issue assessment

**Verdict: valid and actionable on the affected branch.** [Issue #33](https://github.com/rbrtrbrt/jaapje/issues/33) is open, has no comments, and is in the Jaapje board's Todo column. The local checkout is `transplant-aec-poc` at the issue's reported commit, `4af0379d3f729f5d9b61f2a1c79209cbddd4ab92`. GitHub's branch listing currently has no published transplant branch; default `main` is `ff19923ead03c18c598ce7ce5c4f632cea690cc5`. This is not evidence that deployed/default-branch code has the same defect. Sources: `gh issue view 33 --json comments,labels,state,url,projectItems`, `gh api repos/rbrtrbrt/jaapje/branches`, and local Git revision/branch queries.

### Code evidence

- [`agent.py:151-175`](../src/jaapje/agent.py#L151-L175) cancels/awaits the sender, stops capture, and reconnects. [`agent.py:251-253`](../src/jaapje/agent.py#L251-L253) returns on GoAway, entering this lifecycle.
- [`audio.py:689-698`](../src/jaapje/audio.py#L689-L698) closes/clears the bridge but leaves the duplex stream alive. Its comment delegates closure to `stop_output_stream`, which the session loop does not call.
- [`audio.py:633-647`](../src/jaapje/audio.py#L633-L647) treats any existing output stream as sufficient reason not to start capture; consequently it cannot rebuild the removed bridge.
- [`audio.py:573-607`](../src/jaapje/audio.py#L573-L607) accesses the mutable bridge in the callback. The separate-input callback does likewise at lines 652-669, while stop closes the bridge before stopping that stream.
- [`audio.py:310-325`](../src/jaapje/audio.py#L310-L325) puts stop and close in one `try`; a stop exception skips the explicit close call.
- [`agent.py:220-231`](../src/jaapje/agent.py#L220-L231) stops capture before flushing playback. A change that closes the shared stream must also preserve intended shutdown draining.
- [`tests/test_audio.py`](../tests/test_audio.py) covers a close helper, not capture restart or callback teardown. [`tests/test_agent.py`](../tests/test_agent.py) covers shutdown idempotence, not reconnect capture.

### Additional observed behavior

The issue's original stop/start reproduction was accepted as established, not rerun. An in-memory probe executed the real `AudioHAL` and `CaptureBridge` through `.venv/bin/python -c <callback-transition probe>`, replacing only the PortAudio backend. Initial duplex callback delivery was checked against exact PCM bytes. Additional scenarios produced:

```text
Duplex callback after capture stop: AssertionError
Separate-input callback during stop: AssertionError
Separate devices, playback-first: input opened = False
Separate devices, playback-first: capture bridge exists = False
```

The separate-input backend deliberately invoked a callback while `stop_stream()` was in progress, a transition allowed by the upstream contract. These are deterministic lifecycle findings, not acoustic or live-provider verification. The probe exited 0 after recording the expected findings; it created no script or permanent test.

### Proposed implementation

1. Make capture ownership explicit: an output-only stream must not count as running capture. Keep one shared mic/speaker stream for the same-device path; keep independent streams for separate devices.
2. Bind each capture callback to that stream's bridge before opening/starting it. On capture stop, stop and close the capture-owning stream while its bridge remains usable, then close/clear the bridge and release stream ownership. Attempt close even when stop raises; do not silently declare a failed teardown safely restartable.
3. On restart, create a new bridge and capture-owning stream. Preserve shutdown playback drain ordering when closing duplex capture. Do not change Gemini resumption/reconnect policy, channel routing, hardware AEC, gate thresholds, or transplanted processing modules.
4. Add deterministic behavior regressions in `tests/test_audio.py`: exact newly captured PCM after two consecutive restarts; callbacks in flight during stop; idempotent start/stop without duplicate or unreleased streams; separate-device capture including playback-first startup. Exercise actual HAL methods and callbacks, simulating only PortAudio. Cover the consumer-visible shutdown playback behavior if its ordering changes.

Closing/reopening per session is recommended over continuously running duplex plus synchronized bridge swapping: it matches the existing session-scoped capture interface and removes a cross-thread handoff protocol. The tradeoff is reopening the audio device on each reconnect, which needs live verification.

### Completion gate

The issue's acceptance criteria make sense. Automated implementation and regression work are actionable now; acoustic acceptance requires a separate human-confirmed session. Verify ordinary speech before/after reconnect, genuine barge-in while playback is audible, and several uninterrupted replies. Record actual attempt counts, outcomes, volume, distance, speaker connection, and hardware configuration. A short regression trial is not production qualification.

No live audio, Gemini call, or hardware initialization was performed. `task check` was deliberately not run: it includes recording and tone playback. No application code, permanent tests, or GitHub issue/board state was changed.

## Implementation and verification (2026-10-17)

### Implemented lifecycle

- `AudioHAL._input_stream` owns capture in both device modes; duplex output aliases the same stream. An unrelated output-only stream no longer prevents input startup. Playback-first startup on the shared device closes the output-only stream before opening duplex.
- Capture callbacks bind their own bridge before opening the stream. Capture streams open with `start=False`; ownership is published before explicit start. Stop and close run while that bridge remains usable, then successful teardown closes/releases the bridge and stream.
- `_close_stream` attempts close in `finally`, even if stop raises. A teardown error is surfaced and latched: callback state is retained, and subsequent stream starts are refused until process restart. A second close is not treated as proof of quiescence.
- An idle output callback returning `paComplete` no longer drops stream ownership. The inactive stream is explicitly stopped/closed before replacement.
- Agent shutdown drains application playback before closing shared capture/output. Session context exit is attempted even if microphone startup or teardown raises. Gemini reconnect policy, AEC, routing, and gate parameters are unchanged.

### Automated evidence

- `uv run pytest -q tests/test_audio.py tests/test_agent.py`: **17 passed**. Real HAL methods/callbacks with simulated PortAudio cover exact new PCM across two consecutive restarts, separate-device and playback-first operation, callbacks executing during stop/close, idempotence/resource release, failure-state retention/restart refusal, inactive-output cleanup, shutdown rendering exact queued stereo PCM before closure, and session cleanup on teardown error. The established original failure was not rerun merely to reconfirm it.
- `task lint typecheck test`: Ruff passed; strict Pyright reported zero errors/warnings; **164 tests passed**. The suite emits one Google GenAI deprecation warning.
- An in-memory smoke exercised the real agent session loop, sender, event decoder, and HAL with simulated PortAudio/provider: three sessions, two GoAway-triggered reconnects, exact fresh **2048-byte** ASR PCM sent in each session, and all three duplex streams closed exactly once. No file was created.
- Authorized `task check` passed lint/typechecking/164 tests, then hung in its blocking recording harness. It was cancelled, not counted as a successful full invocation. After the hardware recovery below, `task test-audio` passed: **96,256 bytes recorded in 3.02s**, both tone calls completed, exit 0. Thus all component checks passed, but not in one uninterrupted `task check` run.

### Supervised live trial

User explicitly authorized recording, playback, and Gemini conversation, and confirmed physical presence. Initial independent ALSA capture returned `Input/output error`. The authorized software USB reset did not recover it; no process held `/dev/snd/*` open. After the user physically reconnected the XVF3800, the bounded capture probe passed. No watchdog, firmware, gate, or hardware configuration was changed.

Setup: user-reported normal XVF3800 speaker connection, **50cm** speaking distance; actual input/output both selected XVF3800 index 1 (`hw:1,0`). Startup preflight passed firmware **2.0.9** and pinned host revision **e4c2073e1470180746580a6ba5468c9bf45026e1**, including its read-only AEC-setting checks. Gate enabled at **-26dBFS / 600ms window / 280ms active / 800ms preroll**. XVF3800 card-1 PCM playback controls read **100% / 0dB** after the trial; physical speaker gain was unknown to the user and was not changed. The earlier default-card mixer reading of 96% was not the XVF3800 volume.

The temporary, in-memory acceptance runner used normal CLI startup/preflight, actual PortAudio and Gemini. Its `r` control ended receive and exercised the existing stop/context-exit/reconnect path; it did **not** wait for or claim a real provider GoAway. Logs show capture stopped at 20:35:39, a new Gemini connection at 20:35:41, and capture restarted. Session ran approximately 20:34:53–20:40:27; graceful shutdown exited 0. No runner file or background process remains.

| Live scenario | Attempts | Observed result |
| --- | ---: | --- |
| Ordinary speech before reconnect | 1 | User confirmed heard, answered audibly, and reply completed. |
| Ordinary speech after one controlled reconnect | 3 | User confirmed 3/3 heard and answered; all three replies finished cleanly. |
| Replies left to finish without speaking | 4 | Baseline plus three post-reconnect replies; no user-observed false self-interruptions or audible playback problems. |
| Speaking during audible playback | 2 | Both new requests understood and answered, but user reported Jaapje kept talking while the interruption instruction was spoken. **Not a clean barge-in acceptance pass.** |

The log emitted two gate confirmations and two Gemini interruption events, but those do not override the user's audible observation. Ordinary speech across reconnect is verified on this setup; prompt audible interruption remains unaccepted. At the user's request, the unresolved audible overlap was split into [issue #36](https://github.com/rbrtrbrt/jaapje/issues/36), added to the Jaapje board in Todo, and the stream-lifecycle issue #33 was closed. No gate thresholds or barge-in policy were changed. This short trial is not production qualification.

[pyaudio-docs]: https://people.csail.mit.edu/hubert/pyaudio/docs/#pyaudio.PyAudio.Stream.__init__
[pyaudio-source]: https://files.pythonhosted.org/packages/26/1d/8878c7752febb0f6716a7e1a52cb92ac98871c5aa522cba181878091607c/PyAudio-0.2.14.tar.gz
[pa-api]: https://portaudio.com/docs/v19-doxydocs/portaudio_8h.html
[pa-start-stop]: https://portaudio.com/docs/v19-doxydocs/start_stop_abort.html
[pa-close]: https://portaudio.com/docs/v19-doxydocs/terminating_portaudio.html
[pa-front]: https://github.com/PortAudio/portaudio/blob/396fe4b6699ae929d3a685b3ef8a7e97396139a4/src/common/pa_front.c#L1331-L1362
[pa-alsa]: https://github.com/PortAudio/portaudio/blob/396fe4b6699ae929d3a685b3ef8a7e97396139a4/src/hostapi/alsa/pa_linux_alsa.c#L3072-L3144
[pa-unix]: https://github.com/PortAudio/portaudio/blob/396fe4b6699ae929d3a685b3ef8a7e97396139a4/src/os/unix/pa_unix_util.c#L403-L461
