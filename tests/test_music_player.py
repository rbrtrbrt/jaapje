"""Music player public-seam tests: deterministic callback emission, never real audio."""
import asyncio
import threading
from pathlib import Path

import pytest

from jaapje.music.plan_store import Plan, PlannedTrack, PlanStore


def test_plan_store_roundtrips_exact_order_position_and_independent_level(tmp_path: Path) -> None:
    store = PlanStore(tmp_path / "state" / "music.json")
    plan = Plan((PlannedTrack("q1", "trk_one", "alb_a", "rec_a", "Album", "Work", "One", "flac", 12.0), PlannedTrack("q2", "trk_two", "alb_b", None, "Other", None, "Two", "mp3", 8.0)), 0, 44123, 70)
    store.save(plan)
    assert PlanStore(store.path).load() == plan
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_actual_callback_emission_drives_position_recency_and_exact_paused_restore(tmp_path: Path) -> None:
    from jaapje.music.player import MusicPlayer
    player, output, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    assert player.snapshot()["position_seconds"] == 0
    assert recency.snapshot() == {}
    assert output.pull(4410) == b"\x01\x00\x02\x00" * 4410
    player.pause()
    assert player.snapshot()["position_seconds"] == 0.1
    assert list(recency.snapshot()) == ["trk_1"]
    restored = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "plan.json"), recency, decoder_factory=factory)
    assert not restored.is_playing()
    assert restored.snapshot()["position_seconds"] == 0.1
    restored.resume()
    output.pull(441)
    restored.stop()
    assert restored.snapshot()["position_seconds"] == 0.11
    assert restored.has_resumable()
    restored.close()
    player.close()


def test_work_aware_and_track_override_queue_edits_are_stable_and_never_resume(tmp_path):
    from dataclasses import replace

    import pytest

    from jaapje.content_host import ContentUnavailable
    from jaapje.music.player import MusicPlayer
    player, output, selection, _, _, _ = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    extra = replace(selection, track_ids=("trk_4",), label="Extra")
    work_id = player.enqueue(extra, placement="play_next")
    assert [t["track_ids"] for t in player.queue()] == [["trk_2"], ["trk_4"], ["trk_3", "trk_4"]]
    prior_ids = [t["id"] for t in player.queue()]
    direct_id = player.enqueue(extra, placement="after_this_track")
    assert [t["id"] for t in player.queue()] == [direct_id, *prior_ids]
    player.remove(work_id)
    assert work_id not in [t["id"] for t in player.queue()]
    before = player.snapshot()
    with pytest.raises(ContentUnavailable):
        player.remove(work_id)
    assert player.snapshot() == before
    player.clear_queue()
    assert player.queue() == []
    assert player.snapshot()["track_id"] == "trk_1"
    assert not player.is_playing()
    player.close()


def test_paused_navigation_starts_exactly_one_authorized_neighbor_and_boundary_preserves(tmp_path):
    from dataclasses import replace

    import pytest

    from jaapje.content_host import ContentUnavailable
    from jaapje.music.player import MusicPlayer
    player, output, selection, _, _, _ = make_player(tmp_path, MusicPlayer)
    player.replace(replace(selection, track_ids=("trk_2", "trk_3")))
    with pytest.raises(ContentUnavailable):
        player.navigate(-1)
    assert player.snapshot()["track_id"] == "trk_2"
    assert not player.is_playing()
    player.navigate(1)
    assert player.is_playing()
    assert player.snapshot()["track_id"] == "trk_3"
    output.pull(100)
    before = player.snapshot()
    with pytest.raises(ContentUnavailable):
        player.navigate(1)
    assert player.snapshot() == before
    player.pause()
    player.navigate(-1)
    assert player.is_playing()
    assert player.snapshot()["track_id"] == "trk_2"
    assert player.snapshot()["position_seconds"] == 0
    player.close()


def test_music_level_initial_fifty_step_ten_clamps_mutes_and_persists_without_start(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, output, selection, _, _, _ = make_player(tmp_path, MusicPlayer)
    assert player.snapshot()["level"] == 50
    assert player.set_volume(direction="up") == 60
    assert player.set_volume(level=99) == 99
    assert player.set_volume(direction="up") == 100
    assert player.set_volume(level=1) == 1
    assert player.set_volume(direction="down") == 0
    player.replace(selection)
    assert player.snapshot()["level"] == output.level == 0
    assert PlanStore(tmp_path / "plan.json").load().level == 0
    assert not player.is_playing()
    player.close()


def test_natural_end_emits_only_authorized_tracks_without_gaps_and_checkpoints_end(tmp_path):
    from dataclasses import replace

    from jaapje.music.player import MusicPlayer
    player, output, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    catalog.pcm_frames = 100
    player.replace(replace(selection, track_ids=("trk_1", "trk_2", "trk_3")))
    player.resume()
    eventually(lambda: player.snapshot().get("buffered_frames") == 300)
    assert output.pull(300) == b"\x01\x00\x02\x00" * 300
    assert not player.is_playing()
    assert not player.has_resumable()
    eventually(lambda: PlanStore(tmp_path / "plan.json").load().ended)
    eventually(lambda: len(recency.snapshot()) == 3)
    assert player.snapshot()["track_id"] == "trk_3"
    player.close()


def test_changed_exact_source_refuses_resume_without_remapping_plan(tmp_path):
    import pytest

    from jaapje.content_host import ContentUnavailable
    from jaapje.music.player import MusicPlayer
    player, output, selection, recency, catalog, _ = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    output.pull(441)
    player.pause()
    del catalog.tracks["trk_1"]
    with pytest.raises(ContentUnavailable, match="verdwenen|gewijzigd"):
        player.resume()
    assert not player.is_playing()
    assert player.snapshot()["track_id"] == "trk_1"
    assert player.snapshot()["position_seconds"] == .01
    assert len(player.queue()) == 1
    assert list(recency.snapshot()) == ["trk_1"]
    player.close()


def test_output_disconnect_preserves_emitted_position_and_needs_explicit_resume(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, output, selection, _, _, _ = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    output.pull(441)
    output.on_error("De hi-fi-uitgang is losgekoppeld.")
    assert not player.is_playing()
    assert player.snapshot()["position_seconds"] == .01
    assert player.snapshot()["error"] == "De hi-fi-uitgang is losgekoppeld."
    assert output.pull(441) == b"\0" * 441 * 4
    assert player.snapshot()["position_seconds"] == .01
    player.resume()
    output.pull(441)
    assert player.snapshot()["position_seconds"] == .02
    player.close()


def test_decode_lookahead_is_bounded_and_unheard_frames_do_not_advance_saved_position(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, _, selection, recency, _, _ = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    eventually(lambda: player.snapshot()["buffered_frames"] == 88200)
    assert player.snapshot()["position_seconds"] == 0
    assert PlanStore(tmp_path / "plan.json").load().frame == 0
    assert recency.snapshot() == {}
    player.close()


def test_repeated_authorized_track_updates_recency_at_each_actual_beginning(tmp_path):
    from dataclasses import replace
    from datetime import UTC, datetime

    from jaapje.music.player import MusicPlayer
    fake, output, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    fake.close()
    first = datetime(2026, 11, 16, 12, tzinfo=UTC)
    second = datetime(2026, 11, 16, 13, tzinfo=UTC)
    times = iter((first, second))
    catalog.pcm_frames = 100
    player = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "repeat-plan.json"), recency, decoder_factory=factory, clock=lambda: next(times))
    player.replace(replace(selection, track_ids=("trk_1", "trk_1")))
    player.resume()
    eventually(lambda: player.snapshot()["buffered_frames"] == 200)
    assert output.pull(200) == b"\x01\x00\x02\x00" * 200
    player.pause()
    assert recency.snapshot()["trk_1"] == second
    player.close()


def test_discarded_callback_render_never_advances_position_or_recency(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, output, selection, recency, _, _ = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    assert len(output.render(441)) == 441 * 4
    player.pause()
    assert player.snapshot()["position_seconds"] == 0
    assert recency.snapshot() == {}
    assert PlanStore(tmp_path / "plan.json").load().frame == 0
    player.close()


def test_periodic_checkpoint_restores_paused_with_bounded_replay_and_no_unheard_lookahead(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, output, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    player.replace(selection)
    player.resume()
    for _ in range(8):
        eventually(lambda: player.snapshot()["buffered_frames"] >= 11025)
        assert len(output.pull(11025)) == 11025 * 4
    eventually(lambda: PlanStore(tmp_path / "plan.json").load().frame >= 44100)
    emitted = player.snapshot()["position_seconds"]
    saved = PlanStore(tmp_path / "plan.json").load().frame / 44100
    assert 0 < saved <= emitted
    restored = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "plan.json"), recency, decoder_factory=factory)
    assert not restored.is_playing()
    assert 0 <= emitted - restored.snapshot()["position_seconds"] <= 5
    assert restored.snapshot()["track_id"] == "trk_1"
    restored.close()
    player.close()


@pytest.mark.parametrize(("codec", "extension", "encoder"), [("flac", "flac", "flac"), ("mp3", "mp3", "libmp3lame"), ("aac", "m4a", "aac")])
def test_real_codec_player_pipeline_preserves_frame_count_and_boundary_phase(tmp_path, codec, extension, encoder):
    import math
    import struct
    import subprocess

    from test_music_catalog import tag_file

    from jaapje.music import PlayRequest, Resolved, resolve, scan_library
    from jaapje.music.player import MusicPlayer
    from jaapje.music.tags import Codec
    root = tmp_path / "music"
    root.mkdir()
    lengths = (14701, 17777, 19111)
    source = b"".join(struct.pack("<hh", round(14000 * math.sin(2 * math.pi * 997 * i / 44100)), round(11000 * math.sin(2 * math.pi * 619 * i / 44100))) for i in range(sum(lengths)))
    offset = 0
    for n, count in enumerate(lengths, 1):
        path = root / f"{n}.{extension}"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0", "-c:a", encoder, "-b:a", "320k", str(path)], input=source[offset * 4:(offset + count) * 4], check=True, timeout=10)
        tag_file(path, Codec(codec), {"album": "Continuity", "track": n})
        offset += count
    catalog = scan_library(root)
    selection = resolve(catalog, {}, PlayRequest(query="Continuity"))
    assert isinstance(selection, Resolved)
    fake, output, _, recency, _, _ = make_player(tmp_path, MusicPlayer)
    fake.close()
    player = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "real-plan.json"), recency)
    player.replace(selection.selection)
    player.resume()
    eventually(lambda: player.snapshot()["buffered_frames"] == sum(lengths))
    actual = output.pull(sum(lengths))
    assert len(actual) == len(source)
    if codec == "flac":
        assert actual == source
    else:
        expected = [sample[0] for sample in struct.iter_unpack("<h", source)]
        decoded = [sample[0] for sample in struct.iter_unpack("<h", actual)]
        assert math.sqrt(sum((a - b) ** 2 for a, b in zip(decoded, expected, strict=True)) / len(expected)) < 700
        for boundary in (lengths[0], lengths[0] + lengths[1]):
            lo, hi = (boundary - 100) * 2, (boundary + 100) * 2
            errors = {lag: sum((decoded[i] - expected[i + lag * 2]) ** 2 for i in range(lo, hi)) for lag in range(-4, 5)}
            assert min(errors, key=lambda lag: errors[lag]) == 0
            assert math.sqrt(errors[0] / (hi - lo)) < 1500
            assert all(any(decoded[i:i + 32]) for i in range(lo, hi - 32, 32))
    assert not player.is_playing()
    assert player.snapshot()["diagnostics"] == {}
    player.close()


def test_actual_hifi_callback_receipt_counts_muted_source_but_not_failed_output(tmp_path):
    from test_audio_hifi import FakePyAudio

    from jaapje.audio_hifi import HiFiOutput
    from jaapje.music.player import MusicPlayer
    fake, _, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    fake.close()
    pa = FakePyAudio()
    output = HiFiOutput(pa)
    player = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "hifi-plan.json"), recency, decoder_factory=factory)
    try:
        player.replace(selection)
        player.set_volume(level=0)
        player.resume()
        assert pa.streams[0].emit(441)[0] == b"\0" * 441 * 4
        assert player.snapshot()["position_seconds"] == .01
        assert output.emitted_frames == 441
        pa.streams[0].emit(441, status=1)
        eventually(lambda: not player.is_playing())
        assert player.snapshot()["position_seconds"] == .01
        assert output.emitted_frames == 441
        player.pause()
        assert list(recency.snapshot()) == ["trk_1"]
    finally:
        player.close()
        output.close()


def test_player_reports_explicit_continuity_unverified_code_for_unverified_source(tmp_path):
    from jaapje.music.player import MusicPlayer
    player, _, selection, _, _, factory = make_player(tmp_path, MusicPlayer)
    factory.continuity_unverified = True
    factory.diagnostics = ("Encoderopvulling ontbreekt.",)
    player.replace(selection)
    player.resume()
    assert player.snapshot()["diagnostics"]["trk_1"] == ("continuity_unverified", "Encoderopvulling ontbreekt.")
    player.close()


def test_start_navigation_and_resume_keep_loop_live_and_restore_only_emitted_frames(tmp_path, monkeypatch):
    from jaapje.music.player import MusicPlayer

    player, output, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    loop_thread = threading.get_ident()
    calls = []
    save = PlanStore.save
    start = output.start
    read = factory.read

    def off_loop(operation):
        def run(*args, **kwargs):
            calls.append((operation.__name__, threading.get_ident()))
            return operation(*args, **kwargs)
        return run

    monkeypatch.setattr(PlanStore, "save", off_loop(save))
    monkeypatch.setattr(factory, "read", off_loop(read))
    output.start = off_loop(start)

    async def scenario():
        player.replace(selection)
        player.resume()
        await player.wait_started()
        assert output.pull(441) == b"\x01\x00\x02\x00" * 441
        player.navigate(1)
        await player.wait_started()
        assert player.snapshot()["track_id"] == "trk_2"
        assert player.snapshot()["position_seconds"] == 0
        assert output.pull(882) == b"\x01\x00\x02\x00" * 882
        player.pause()
        await asyncio.to_thread(player.close)

        plan = PlanStore(tmp_path / "plan.json")
        assert plan.load().frame == 882
        assert set(recency.snapshot()) == {"trk_1", "trk_2"}
        restored = MusicPlayer(lambda: catalog, output, plan, recency, decoder_factory=factory)
        assert not restored.is_playing()
        restored.resume()
        await restored.wait_started()
        assert restored.snapshot()["track_id"] == "trk_2"
        assert output.pull(441) == b"\x01\x00\x02\x00" * 441
        assert restored.snapshot()["position_seconds"] == .03
        await asyncio.to_thread(restored.close)

    asyncio.run(scenario())
    assert {"read", "save", "start"} <= {name for name, _ in calls}
    assert all(thread != loop_thread for _, thread in calls)


def test_slow_checkpoint_does_not_block_wake_or_publish_a_superseded_failure(tmp_path, monkeypatch):
    from dataclasses import replace

    from jaapje.content_host import ContentHost
    from jaapje.music.player import MusicPlayer
    from jaapje.music.resolve import SelectionWarning

    player, output, selection, recency, _, _ = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    host.register(player)
    entered, release = threading.Event(), threading.Event()
    save = PlanStore.save

    def slow_save(store, plan):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
            raise OSError("old disk error")
        save(store, plan)

    monkeypatch.setattr(PlanStore, "save", slow_save)

    async def scenario():
        try:
            player.replace(selection)
            player.resume()
            assert await asyncio.to_thread(entered.wait, 1)
            assert not release.is_set()
            assert output.pull(441) == bytes(441 * 4)
            activation = host.begin_activation()
            assert not player.is_playing()
            host.end_activation(activation)
            player.replace(replace(selection, track_ids=("trk_4",),
                                   warnings=(SelectionWarning("incomplete_album", "Onvolledig."),)))
            player.resume()
            release.set()
            await player.wait_started()
            assert player.snapshot()["error"] is None
            assert player.snapshot()["track_id"] == "trk_4"
            assert player.snapshot()["warning_required"] is True
            assert output.pull(441) == b"\x01\x00\x02\x00" * 441
        finally:
            release.set()
            await asyncio.to_thread(player.close)

    asyncio.run(scenario())
    saved = PlanStore(tmp_path / "plan.json").load()
    assert saved.tracks[0].track_id == "trk_4"
    assert saved.tracks[0].warning_required
    assert saved.frame == 441
    assert list(recency.snapshot()) == ["trk_4"]


@pytest.mark.parametrize("interrupt", ["wake", "outage", "cancel", "close"])
def test_pending_prebuffer_is_immediately_fenced_by_host_or_waiter(tmp_path, interrupt):
    from jaapje.content_host import ContentHost, StartOutcome
    from jaapje.music.player import MusicPlayer

    player, output, selection, recency, _, factory = make_player(tmp_path, MusicPlayer)
    host = ContentHost()
    host.register(player)
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def blocked_read(self, frames):
        entered.set()
        assert release.wait(2)
        raise OSError("obsolete decoder")

    def decoder_closed(self):
        closed.set()

    factory.read = blocked_read
    factory.close = decoder_closed

    async def scenario():
        activation = host.begin_activation()
        player.replace(selection)
        host.request_start(player.kind, activation).commit(player.resume)
        try:
            assert host.end_activation(activation) is StartOutcome.STARTED
            assert await asyncio.to_thread(entered.wait, 1)
            assert player.is_playing()
            waiting = asyncio.create_task(player.wait_started())
            await asyncio.sleep(0)
            assert not waiting.done()
            if interrupt == "cancel":
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
            else:
                if interrupt == "wake":
                    host.begin_activation()
                elif interrupt == "outage":
                    host.suspend()
                    host.restore()
                else:
                    player.close()
                await asyncio.wait_for(waiting, 1)
            assert not player.is_playing()
            assert output.pull(100) == bytes(400)
        finally:
            release.set()
            await asyncio.to_thread(player.close)
        assert await asyncio.to_thread(closed.wait, 1)
        assert player.snapshot()["error"] is None
        assert player.snapshot()["position_seconds"] == 0
        assert recency.snapshot() == {}

    asyncio.run(scenario())


def test_superseded_device_start_cannot_emit_or_fail_new_playback(tmp_path):
    from jaapje.music.player import MusicPlayer

    player, output, selection, recency, _, _ = make_player(tmp_path, MusicPlayer)
    entered, release = threading.Event(), threading.Event()
    start = output.start
    old = []

    def delayed(render, on_error, *, on_emitted):
        if not old:
            old.append((render, on_error, on_emitted))
            entered.set()
            assert release.wait(2)
            on_error("obsolete device")
            raise OSError("obsolete device")
        start(render, on_error, on_emitted=on_emitted)

    output.start = delayed

    async def scenario():
        try:
            player.replace(selection)
            player.resume()
            assert await asyncio.to_thread(entered.wait, 1)
            render, error, emitted = old[0]
            assert render(441) == b""
            emitted(441)
            assert player.snapshot()["position_seconds"] == 0
            player.navigate(1)
            release.set()
            await player.wait_started()
            assert render(441) == b""
            emitted(441)
            error("late disconnect")
            assert player.snapshot()["error"] is None
            assert player.snapshot()["track_id"] == "trk_2"
            assert player.snapshot()["position_seconds"] == 0
            assert output.pull(441) == b"\x01\x00\x02\x00" * 441
        finally:
            release.set()
            await asyncio.to_thread(player.close)
        assert list(recency.snapshot()) == ["trk_2"]

    asyncio.run(scenario())


def test_cancel_during_hifi_open_permanently_fences_late_native_callback(tmp_path):
    from test_audio_hifi import FakePyAudio

    from jaapje.audio_hifi import HiFiOutput
    from jaapje.music.player import MusicPlayer

    entered, release = threading.Event(), threading.Event()

    opened = threading.Event()

    class SlowDevice(FakePyAudio):
        def open(self, **kwargs):
            entered.set()
            assert release.wait(2)
            stream = super().open(**kwargs)
            opened.set()
            return stream

    device = SlowDevice()
    output = HiFiOutput(device)
    fake, _, selection, recency, catalog, factory = make_player(tmp_path, MusicPlayer)
    fake.close()
    player = MusicPlayer(lambda: catalog, output, PlanStore(tmp_path / "plan.json"), recency,
                         decoder_factory=factory)

    async def scenario():
        try:
            player.replace(selection)
            player.resume()
            waiting = asyncio.create_task(player.wait_started())
            assert await asyncio.to_thread(entered.wait, 1)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert not player.is_playing()
            release.set()
            assert await asyncio.to_thread(opened.wait, 1)
            assert device.streams[0].emit(441)[0] == bytes(441 * 4)
            assert output.emitted_frames == 0
            assert player.snapshot()["position_seconds"] == 0
            assert recency.snapshot() == {}
        finally:
            release.set()
            await asyncio.to_thread(player.close)
            await asyncio.to_thread(output.close)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["disk", "decode", "output"])
def test_failed_async_start_is_safe_paused_and_never_charges_recency(tmp_path, monkeypatch, failure):
    from jaapje.content_host import ContentUnavailable
    from jaapje.music.player import MusicPlayer

    player, output, selection, recency, _, factory = make_player(tmp_path, MusicPlayer)

    def fail(*args, **kwargs):
        raise OSError("secret native error")

    if failure == "disk":
        monkeypatch.setattr(PlanStore, "save", fail)
    elif failure == "decode":
        factory.read = fail
    else:
        output.start = fail

    async def scenario():
        player.replace(selection)
        player.resume()
        with pytest.raises(ContentUnavailable, match="muziek") as error:
            await player.wait_started()
        assert "secret" not in error.value.reason
        assert player.snapshot()["error"] == error.value.reason
        assert not player.is_playing()
        assert player.snapshot()["track_id"] == "trk_1"
        assert player.snapshot()["position_seconds"] == 0
        assert recency.snapshot() == {}
        await player.wait_started()

    asyncio.run(scenario())
    monkeypatch.undo()
    player.close()


def eventually(predicate):
    import time
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.001)


def make_player(tmp_path, player_type):
    from io import BytesIO
    from types import SimpleNamespace

    from jaapje.music.catalog import AlbumId, Completeness, TrackId
    from jaapje.music.recency import RecencyStore
    from jaapje.music.resolve import ListeningSelection, SelectionKind
    from jaapje.music.tags import Codec, TrackTags

    class Output:
        def __init__(self):
            self.render = None
            self.on_error = None
            self.level = 50
        def start(self, render, on_error, *, on_emitted=None):
            self.render, self.on_error, self.on_emitted = render, on_error, on_emitted
        def stop(self):
            self.render = None
        def set_level(self, level):
            self.level = level
        def pull(self, frames):
            if not self.render:
                return b"\0" * frames * 4
            pcm = self.render(frames)
            if self.on_emitted:
                self.on_emitted(len(pcm) // 4)
            return pcm

    class Catalog:
        def __init__(self):
            self.pcm_frames = 441000
            self.tracks = {TrackId(f"trk_{n}"): SimpleNamespace(id=TrackId(f"trk_{n}"), codec=Codec.FLAC, duration_seconds=10., tags=TrackTags(title=f"Track {n}", work_title="Work" if n < 3 else None), album_id=AlbumId("alb_1"), recording_id="rec_1" if n < 3 else None) for n in range(1, 5)}
            self.albums = {AlbumId("alb_1"): SimpleNamespace(title="Album")}
        def open_track(self, track_id):
            if track_id not in self.tracks:
                from jaapje.music.catalog import SourceUnavailableError
                raise SourceUnavailableError("missing")
            return BytesIO(b"\x01\x00\x02\x00" * self.pcm_frames)

    class Decoder:
        continuity_unverified = False
        diagnostics = ()
        def __init__(self, handle, *, start_frame=0, codec=None):
            self.handle = handle
            handle.seek(start_frame * 4)
        def read(self, frames):
            return self.handle.read(frames * 4)
        def close(self):
            pass

    output, catalog = Output(), Catalog()
    recency = RecencyStore(tmp_path / "recency.json")
    selection = ListeningSelection(SelectionKind.ALBUM, tuple(catalog.tracks), AlbumId("alb_1"), None, "Album", Completeness.COMPLETE, (), 1)
    player = player_type(lambda: catalog, output, PlanStore(tmp_path / "plan.json"), recency, decoder_factory=Decoder)
    return player, output, selection, recency, catalog, Decoder
