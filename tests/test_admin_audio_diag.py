"""Audio diagnostics controller (#92): bounded, single-flight, fenced test tones."""

import asyncio
import contextlib
import math
import struct
from dataclasses import dataclass, field

import pytest

from jaapje.admin import (
    AudioDiagnostics,
    DiagnosticStatus,
    Route,
    RouteInfo,
    ToneFormat,
    ToneReport,
    tone,
)
from jaapje.admin import _audio_diag as audio_diag


@dataclass
class Output:
    """Fake host/HAL side: records pauses and renders, can hold or fail a render."""

    available: dict[Route, bool] = field(default_factory=lambda: {"speech": True, "hifi": True})
    conversation: bool = False
    hold: bool = False
    report: ToneReport | None = None
    error: Exception | None = None
    events: list[str] = field(default_factory=list[str])
    played: list[tuple[Route, int, ToneFormat]] = field(
        default_factory=list[tuple[Route, int, ToneFormat]]
    )
    cancelled: int = 0
    release: asyncio.Event = field(default_factory=asyncio.Event)

    def routes(self) -> list[RouteInfo]:
        return [
            RouteInfo("speech", "XVF3800 (hw:2,0)", self.available["speech"], None),
            RouteInfo(
                "hifi",
                "PCM2704 (hw:3,0)",
                self.available["hifi"],
                None if self.available["hifi"] else "device_missing",
            ),
        ]

    async def pause_content(self) -> None:
        self.events.append("pause")

    async def play_tone(self, route: Route, pcm: bytes, fmt: ToneFormat) -> ToneReport:
        self.events.append(f"play:{route}")
        self.played.append((route, len(pcm), fmt))
        try:
            if self.hold:
                await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error is not None:
            raise self.error
        frames = len(pcm) // (2 * fmt.channels)
        return self.report or ToneReport("completed", frames)


def controller(output: Output) -> AudioDiagnostics:
    return AudioDiagnostics(
        routes=output.routes,
        conversation_active=lambda: output.conversation,
        pause_content=output.pause_content,
        play_tone=output.play_tone,
    )


async def settle(diagnostics: AudioDiagnostics) -> DiagnosticStatus:
    for _ in range(100):
        await asyncio.sleep(0)
        if diagnostics.status().state not in {"accepted", "rendering"}:
            break
    return diagnostics.status()


@pytest.mark.parametrize(
    ("route", "rate", "channels"), [("speech", 16_000, 1), ("hifi", 44_100, 2)]
)
def test_each_route_tone_is_two_seconds_440_hz_minus_20_dbfs_with_fades(
    route: Route, rate: int, channels: int,
) -> None:
    pcm = tone(route)
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert len(samples) == 2 * rate * channels
    reference = samples[::channels]
    for channel in range(channels):
        signal = samples[channel::channels]
        assert signal == reference
        peak = max(abs(sample) for sample in signal)
        assert abs(20 * math.log10(peak / 32767) - -20.0) < 0.05
        assert signal[0] == signal[-1] == 0
        edge_frames = rate // 200  # first/last 5 ms stay below 30% of full peak
        assert max(abs(sample) for sample in signal[:edge_frames]) < peak * 0.3
        assert max(abs(sample) for sample in signal[-edge_frames:]) < peak * 0.3
        crossings = sum(
            1 for first, second in zip(signal, signal[1:], strict=False) if first < 0 <= second
        )
        assert 875 <= crossings <= 881  # 440 Hz over 2 seconds on this route's clock


def test_status_and_route_listing_never_start_a_signal() -> None:
    async def scenario() -> tuple[Output, DiagnosticStatus, tuple[RouteInfo, ...]]:
        output = Output()
        diagnostics = controller(output)
        for _ in range(3):
            diagnostics.status()
            routes = diagnostics.routes()
        await asyncio.sleep(0)
        return output, diagnostics.status(), routes

    output, status, routes = asyncio.run(scenario())

    assert output.events == []
    assert status.state == "idle"
    assert [(info.route, info.device) for info in routes] == [
        ("speech", "XVF3800 (hw:2,0)"),
        ("hifi", "PCM2704 (hw:3,0)"),
    ]


def test_accepted_test_pauses_content_before_rendering_on_exactly_that_route() -> None:
    async def scenario() -> tuple[str, Output, DiagnosticStatus]:
        output = Output()
        diagnostics = controller(output)
        result = diagnostics.start_test("hifi")
        return result, output, await settle(diagnostics)

    result, output, status = asyncio.run(scenario())

    assert result == "accepted"
    assert output.events == ["pause", "play:hifi"]
    assert output.played == [("hifi", 352_800, ToneFormat(44_100, 2))]
    assert (status.state, status.route, status.rendered_seconds) == ("completed", "hifi", 2.0)


def test_second_start_while_running_is_busy_and_stop_ends_the_render() -> None:
    async def scenario() -> tuple[list[str], Output, DiagnosticStatus, DiagnosticStatus]:
        output = Output(hold=True)
        diagnostics = controller(output)
        results = [diagnostics.start_test("speech")]
        await asyncio.sleep(0.01)
        results += [diagnostics.start_test("speech"), diagnostics.start_test("hifi")]
        running = diagnostics.status()
        stopped = await diagnostics.stop()
        await asyncio.sleep(0.01)
        return results, output, running, stopped

    results, output, running, stopped = asyncio.run(scenario())

    assert results == ["accepted", "busy", "busy"]
    assert output.events == ["pause", "play:speech"]  # one render, no overlap
    assert running.state == "rendering"
    assert output.cancelled == 1
    assert stopped.state == "stopped"


def test_unavailable_route_refuses_without_fallback_and_conversation_is_busy() -> None:
    async def scenario() -> tuple[list[str], Output]:
        output = Output(available={"speech": True, "hifi": False})
        diagnostics = controller(output)
        results = [diagnostics.start_test("hifi")]
        output.conversation = True
        results.append(diagnostics.start_test("speech"))
        await asyncio.sleep(0.01)
        return results, output

    results, output = asyncio.run(scenario())

    assert results == ["unavailable", "busy"]
    assert output.events == []


def test_partial_render_is_uncertain_and_output_errors_fail_without_retry() -> None:
    async def scenario() -> tuple[DiagnosticStatus, DiagnosticStatus, Output]:
        output = Output(report=ToneReport("completed", 8_000))
        diagnostics = controller(output)
        diagnostics.start_test("speech")
        partial = await settle(diagnostics)
        output.report = None
        output.error = OSError("device gone")
        diagnostics.start_test("speech")
        failed = await settle(diagnostics)
        await asyncio.sleep(0.01)
        return partial, failed, output

    partial, failed, output = asyncio.run(scenario())

    assert (partial.state, partial.rendered_seconds, partial.reason) == (
        "uncertain",
        0.5,
        "incomplete_render",
    )
    assert (failed.state, failed.reason) == ("failed", "output_error:OSError")
    assert output.events == ["pause", "play:speech", "pause", "play:speech"]  # no retries


def test_a_hung_output_is_abandoned_after_the_watchdog_as_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_diag, "WATCHDOG_MARGIN_SECONDS", -1.95)  # 50 ms total

    async def scenario() -> tuple[DiagnosticStatus, Output]:
        output = Output(hold=True)
        diagnostics = controller(output)
        diagnostics.start_test("speech")
        await asyncio.sleep(0.3)
        return diagnostics.status(), output

    status, output = asyncio.run(scenario())

    assert (status.state, status.reason) == ("uncertain", "output_timeout")
    assert output.cancelled == 1  # the render was cancelled, not left running


def test_a_conversation_starting_during_the_pause_fences_the_render() -> None:
    async def scenario() -> tuple[DiagnosticStatus, Output]:
        output = Output()

        async def pause_then_wake() -> None:
            output.events.append("pause")
            output.conversation = True

        diagnostics = AudioDiagnostics(
            routes=output.routes,
            conversation_active=lambda: output.conversation,
            pause_content=pause_then_wake,
            play_tone=output.play_tone,
        )
        diagnostics.start_test("speech")
        return await settle(diagnostics), output

    status, output = asyncio.run(scenario())

    assert (status.state, status.reason) == ("failed", "conversation_started")
    assert output.events == ["pause"]


def test_stop_immediately_after_admission_prevents_late_sound_and_settles_stopped() -> None:
    async def scenario() -> None:
        output = Output()
        diagnostics = controller(output)
        assert diagnostics.start_test("speech") == "accepted"
        stopped = await diagnostics.stop()
        assert stopped.state == "stopped"
        await asyncio.sleep(0)
        assert output.events == []
        await diagnostics.close()

    asyncio.run(scenario())


def test_shared_activation_lock_covers_pause_render_and_cancelled_output_cleanup() -> None:
    async def scenario() -> None:
        lock = asyncio.Lock()
        paused, release_pause = asyncio.Event(), asyncio.Event()
        rendering, cleanup = asyncio.Event(), asyncio.Event()
        release_cleanup, wake_waiting, wake_acquired = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sounding = False
        output = Output()

        async def pause() -> None:
            paused.set()
            await release_pause.wait()

        async def render(route: Route, pcm: bytes, fmt: ToneFormat) -> ToneReport:
            nonlocal sounding
            sounding = True
            rendering.set()
            try:
                await asyncio.Event().wait()
            finally:
                sounding = False
                cleanup.set()
                await release_cleanup.wait()
            return ToneReport("completed", 0)

        async def wake() -> None:
            wake_waiting.set()
            async with lock:
                wake_acquired.set()

        diagnostics = AudioDiagnostics(
            routes=output.routes, conversation_active=lambda: False,
            pause_content=pause, play_tone=render, activation_lock=lock,
        )
        try:
            assert diagnostics.start_test("speech") == "accepted"
            await asyncio.wait_for(paused.wait(), 1)
            waiter = asyncio.create_task(wake())
            await asyncio.wait_for(wake_waiting.wait(), 1)
            assert not wake_acquired.is_set()
            release_pause.set()
            await asyncio.wait_for(rendering.wait(), 1)
            assert sounding and not wake_acquired.is_set()
            stopped = asyncio.create_task(diagnostics.stop())
            await asyncio.wait_for(cleanup.wait(), 1)
            assert not sounding and not wake_acquired.is_set()
            release_cleanup.set()
            assert (await asyncio.wait_for(stopped, 1)).state == "stopped"
            await asyncio.wait_for(waiter, 1)
            assert wake_acquired.is_set() and not lock.locked()
        finally:
            release_pause.set()
            release_cleanup.set()
            await diagnostics.close()

    asyncio.run(scenario())


def test_conversation_winning_shared_lock_race_prevents_pause_and_render() -> None:
    async def scenario() -> None:
        lock = asyncio.Lock()
        output = Output()
        diagnostics = AudioDiagnostics(
            routes=output.routes, conversation_active=lambda: output.conversation,
            pause_content=output.pause_content, play_tone=output.play_tone, activation_lock=lock,
        )
        async with lock:
            assert diagnostics.start_test("hifi") == "accepted"
            await asyncio.sleep(0)
            output.conversation = True
        status = await settle(diagnostics)
        assert (status.state, status.reason) == ("failed", "conversation_started")
        assert output.events == [] and not lock.locked()
        await diagnostics.close()

    asyncio.run(scenario())


def test_cancelled_stop_waiter_and_repeated_stop_close_cannot_interrupt_output_cleanup() -> None:
    async def scenario() -> None:
        lock = asyncio.Lock()
        rendering, cleaning, release_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
        silenced, wake_acquired = asyncio.Event(), asyncio.Event()
        output = Output()

        async def render(route: Route, pcm: bytes, fmt: ToneFormat) -> ToneReport:
            rendering.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release_cleanup.wait()
                silenced.set()
            return ToneReport("stopped", 0)

        async def wake() -> None:
            async with lock:
                wake_acquired.set()

        diagnostics = AudioDiagnostics(
            routes=output.routes, conversation_active=lambda: False,
            pause_content=output.pause_content, play_tone=render, activation_lock=lock,
        )
        try:
            assert diagnostics.start_test("hifi") == "accepted"
            await asyncio.wait_for(rendering.wait(), 1)
            first = asyncio.create_task(diagnostics.stop())
            await asyncio.wait_for(cleaning.wait(), 1)
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            again = asyncio.create_task(diagnostics.stop())
            closing = asyncio.create_task(diagnostics.close())
            waiter = asyncio.create_task(wake())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not silenced.is_set() and not wake_acquired.is_set() and lock.locked()
            assert not again.done() and not closing.done()
            release_cleanup.set()
            await asyncio.wait_for(asyncio.gather(again, closing, waiter), 1)
            assert silenced.is_set() and wake_acquired.is_set() and not lock.locked()
            assert diagnostics.status().state == "stopped"
        finally:
            release_cleanup.set()
            await diagnostics.close()

    asyncio.run(scenario())
