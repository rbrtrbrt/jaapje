"""Caregiver inspection through real admitted HTTP and isolated local storage."""

import asyncio
import contextlib
import http.client
import io
import os
import re
import threading
import time
import wave
from collections.abc import AsyncIterator, Mapping
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest
from google import genai

from jaapje.admin import AdminPanel
from jaapje.conversation_archive import ArchiveConfig, ConversationArchive
from jaapje.habit_analysis import HabitAnalysis
from jaapje.health import RuntimeHealth
from jaapje.memory import MemoryStore, MemoryWorker
from jaapje.transcript import (
    ConversationTranscript,
    TranscriptBrowser,
    TranscriptConfig,
    TranscriptWriter,
)


def fetch(
    port: int, target: str, *, method: str = "GET",
    headers: Mapping[str, str] | None = None, body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, target, body=body, headers=dict(headers or {}))
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@contextlib.asynccontextmanager
async def serving(
    root: Path, *, recordings: ConversationArchive | None = None,
    transcripts: TranscriptBrowser | None = None,
) -> AsyncIterator[AdminPanel]:
    health = RuntimeHealth()
    memory = MemoryWorker(MemoryStore(root / "memory"))
    panel = AdminPanel(
        health, health.snapshot, memory,
        analysis=HabitAnalysis(memory, None, genai.Client),
        loop=asyncio.get_running_loop(), recordings=recordings, transcripts=transcripts,
    )
    assert panel.start("lo", 0)
    try:
        yield panel
    finally:
        await panel.close()
        await memory.close()


def test_canonical_transcript_is_inspectable_over_http_without_audio_recording(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = TranscriptConfig(tmp_path / "text")
        writer = TranscriptWriter(config)
        ledger = ConversationTranscript(writer)
        session = ledger.start_session()
        ledger.input("Welke krant <script>privé</script>?")
        ledger.output("Dit is gegenereerd, niet bewezen gehoord.")
        ledger.interrupt()
        ledger.rendered("interrupted")
        ledger.end_session()
        assert await writer.close()
        async with serving(tmp_path, transcripts=TranscriptBrowser(config)) as panel:
            status, headers, body = await asyncio.to_thread(fetch, panel.port, "/conversations")
            assert status == 200
            assert b"/conversations/transcripts/" in body
            assert session.encode() in body
            assert b"media-src 'self'" in headers["Content-Security-Policy"].encode()
            page = TranscriptBrowser(config).sessions()
            item = page["items"][0]
            run, actual_session = item["run_id"], item["session_id"]
            status, _, body = await asyncio.to_thread(
                fetch, panel.port, f"/conversations/transcripts/{run}/{actual_session}"
            )
            assert status == 200
            assert "Welke krant &lt;script&gt;privé&lt;/script&gt;?" in body.decode()
            assert b"<script>" not in body
            assert b"generated_not_heard" in body
            assert b"interrupted" in body
            assert b"user" in body and b"agent" in body
            assert b"autoplay" not in body
    asyncio.run(scenario())


def test_recording_toggle_requires_same_origin_confirmation_and_current_revision(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        try:
            async with serving(tmp_path, recordings=archive) as panel:
                initial = archive.snapshot()
                revision = str(initial["revision"])
                fields = {"enabled": "on", "revision": revision, "confirm": "recording"}

                async def post(values: Mapping[str, str], *, same_origin: bool = True) -> int:
                    headers = {"Content-Type": "application/x-www-form-urlencoded"}
                    if same_origin:
                        headers["Sec-Fetch-Site"] = "same-origin"
                    status, _, _ = await asyncio.to_thread(
                        fetch, panel.port, "/conversations/recording", method="POST",
                        headers=headers, body=urlencode(values).encode(),
                    )
                    return status

                assert await post(fields, same_origin=False) == 403
                assert await post({**fields, "confirm": ""}) == 400
                assert await post({**fields, "enabled": "maybe"}) == 400
                assert await post({**fields, "revision": "stale"}) == 409
                assert archive.snapshot()["enabled"] is False
                assert archive.snapshot()["revision"] == revision
                assert await post(fields) == 200
                enabled = archive.snapshot()
                assert enabled["enabled"] is True
                assert enabled["revision"] != revision
                assert await post({**fields, "enabled": "off"}) == 409
                assert archive.snapshot()["enabled"] is True
                assert await post({
                    "enabled": "off", "revision": str(enabled["revision"]), "confirm": "recording",
                }) == 200
                assert archive.snapshot()["enabled"] is False
                status, _, html = await asyncio.to_thread(fetch, panel.port, "/conversations")
                assert status == 200
                assert b'name="revision"' in html and b'name="confirm"' in html
                assert b"14" in html and b"21474836480" in html
        finally:
            assert await archive.close()
    asyncio.run(scenario())


async def recorded(archive: ConversationArchive, *, frames: int = 2) -> str:
    result = await asyncio.to_thread(archive.set_enabled, True, str(archive.snapshot()["revision"]))
    assert result["status"] == "ok"
    origin = time.monotonic_ns()
    identifier = archive.begin(
        "a" * 32, started_at_ns=origin, timestamp_utc="2026-11-16T09:00:00+00:00",
    )
    assert identifier is not None
    archive.capture_input(b"\x01\x00\xfe\xff" * (frames // 2), origin)
    archive.capture_output(b"\x03\x00\xfc\xff" * (frames // 2), origin)
    archive.finish(identifier)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        item = await asyncio.to_thread(archive.recording, identifier)
        if item is not None and item.get("has_audio") and item.get("outcome") == "completed":
            return identifier
        await asyncio.sleep(0.01)
    raise AssertionError("real archive did not finalize")


def test_finalized_audio_native_playback_download_head_and_single_ranges(tmp_path: Path) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        try:
            identifier = await recorded(archive)
            assert archive.set_enabled(False, str(archive.snapshot()["revision"]))["status"] == "ok"
            async with serving(tmp_path, recordings=archive) as panel:
                path = f"/conversations/audio/{identifier}.wav"
                status, headers, data = await asyncio.to_thread(fetch, panel.port, path)
                assert status == 200
                assert headers["Content-Type"] == "audio/wav"
                assert headers["Cache-Control"] == "no-store"
                assert headers["X-Content-Type-Options"] == "nosniff"
                assert headers["Accept-Ranges"] == "bytes"
                assert headers["Content-Disposition"].startswith("inline;")
                assert str(tmp_path) not in str(headers)
                with wave.open(io.BytesIO(data), "rb") as audio:
                    assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (2, 2, 16000)
                    assert audio.readframes(2) == b"\x01\x00\x03\x00\xfe\xff\xfc\xff"
                status, head, empty = await asyncio.to_thread(fetch, panel.port, path, method="HEAD")
                assert status == 200 and empty == b""
                assert int(head["Content-Length"]) == len(data)
                for requested, start, end in [
                    ("bytes=0-3", 0, 3), ("bytes=44-", 44, len(data) - 1),
                    ("bytes=-4", len(data) - 4, len(data) - 1),
                    ("bytes=0-99999", 0, len(data) - 1),
                ]:
                    status, partial, content = await asyncio.to_thread(
                        fetch, panel.port, path, headers={"Range": requested},
                    )
                    assert status == 206
                    assert content == data[start:end + 1]
                    assert partial["Content-Range"] == f"bytes {start}-{end}/{len(data)}"
                    assert int(partial["Content-Length"]) == end - start + 1
                for requested in ["bytes=99999-", "bytes=2-1", "bytes=-0", "bytes=0-1,4-5", "items=0-1"]:
                    status, rejected, content = await asyncio.to_thread(
                        fetch, panel.port, path, headers={"Range": requested},
                    )
                    assert status == 416 and content == b""
                    assert rejected["Content-Range"] == f"bytes */{len(data)}"
                status, download, content = await asyncio.to_thread(fetch, panel.port, path + "?download=1")
                assert status == 200 and content == data
                assert download["Content-Disposition"].startswith("attachment;")
                status, _, detail = await asyncio.to_thread(
                    fetch, panel.port, f"/conversations/recordings/{identifier}",
                )
                assert status == 200
                assert b'<audio controls preload="none"' in detail
                assert path.encode() in detail and b"?download=1" in detail
                assert b"autoplay" not in detail
                assert b"Geen gekoppeld transcript" in detail
                status, _, listing = await asyncio.to_thread(fetch, panel.port, "/conversations")
                assert status == 200 and identifier.encode() in listing
                assert archive.snapshot()["enabled"] is False
        finally:
            assert await archive.close()
    asyncio.run(scenario())


def test_audio_admission_refuses_cross_site_bad_host_paths_and_closes_open_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        opened: list[int] = []
        native_open, native_close = archive.open_audio, os.close
        pending_closes: dict[int, threading.Event] = {}
        closed: list[threading.Event] = []

        def inspect_open(identifier: str):
            asset = native_open(identifier)
            if asset is not None:
                opened.append(asset.fd)
                done = threading.Event()
                pending_closes[asset.fd] = done
                closed.append(done)
            return asset

        def observe_close(fd: int):
            native_close(fd)
            done = pending_closes.pop(fd, None)
            if done is not None:
                done.set()

        monkeypatch.setattr(os, "close", observe_close)
        monkeypatch.setattr(archive, "open_audio", inspect_open)
        try:
            identifier = await recorded(archive)
            async with serving(tmp_path, recordings=archive) as panel:
                path = f"/conversations/audio/{identifier}.wav"
                before = archive.snapshot()
                for headers in [
                    {"Host": "attacker.invalid"},
                    {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-site"},
                    {"Origin": "https://attacker.invalid"},
                    {"Sec-Fetch-Site": "same-origin", "Origin": "https://attacker.invalid"},
                ]:
                    status, _, content = await asyncio.to_thread(fetch, panel.port, path, headers=headers)
                    assert status == 403 and not content.startswith(b"RIFF")
                assert opened == []
                for target in [
                    path + "?download=1&download=1", path + "?path=/etc/passwd",
                    "/conversations/audio/../../.env.wav",
                    "/conversations/audio/%2e%2e%2f.env.wav",
                    "/conversations/recordings/../../.env",
                ]:
                    status, _, content = await asyncio.to_thread(fetch, panel.port, target)
                    assert status in {400, 404}
                    assert not content.startswith(b"RIFF") and str(tmp_path).encode() not in content
                for method, headers, expected in [
                    ("HEAD", {}, 200),
                    ("GET", {"Range": "bytes=999999-"}, 416),
                    ("HEAD", {"Range": "bytes=-4"}, 206),
                    ("GET", {}, 200),
                    ("GET", {"Origin": f"http://127.0.0.1:{panel.port}"}, 200),
                ]:
                    status, _, _ = await asyncio.to_thread(
                        fetch, panel.port, path, method=method, headers=headers,
                    )
                    assert status == expected
                    # The client can receive the last byte before the handler's
                    # finally runs; track this descriptor's actual close rather
                    # than racing fstat against descriptor-number reuse.
                    assert await asyncio.to_thread(closed[-1].wait, 1)
                assert archive.snapshot() == before
        finally:
            assert await archive.close()
    asyncio.run(scenario())


def test_native_setting_timeout_is_not_retried_or_claimed_successful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        native_set = archive.set_enabled
        attempts = 0

        def uncertain(enabled: bool, expected_revision: str):
            nonlocal attempts
            attempts += 1
            assert native_set(enabled, expected_revision)["status"] == "ok"
            raise TimeoutError("response lost after native persistent mutation")

        monkeypatch.setattr(archive, "set_enabled", uncertain)
        try:
            async with serving(tmp_path, recordings=archive) as panel:
                status, _, content = await asyncio.to_thread(
                    fetch, panel.port, "/conversations/recording", method="POST",
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    body=urlencode({
                        "enabled": "on", "revision": archive.snapshot()["revision"],
                        "confirm": "recording",
                    }).encode(),
                )
                assert status == 503 and attempts == 1
                assert archive.snapshot()["enabled"] is True
                assert b"outcome_uncertain" in content
                assert b"duurzaam opgeslagen" not in content
        finally:
            assert await archive.close()
    asyncio.run(scenario())


def test_audio_stream_is_chunk_bounded_does_not_block_pages_and_closes_on_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        opened: list[int] = []
        entered, release = threading.Event(), threading.Event()
        native_open, native_read = archive.open_audio, os.pread
        counts: list[int] = []

        def inspect_open(identifier: str):
            asset = native_open(identifier)
            if asset is not None:
                opened.append(asset.fd)
            return asset

        def paused_read(fd: int, count: int, offset: int) -> bytes:
            if fd in opened:
                counts.append(count)
                entered.set()
                assert release.wait(3), "test did not release stream"
            return native_read(fd, count, offset)

        monkeypatch.setattr(archive, "open_audio", inspect_open)
        monkeypatch.setattr(os, "pread", paused_read)
        try:
            identifier = await recorded(archive, frames=20000)
            async with serving(tmp_path, recordings=archive) as panel:
                path = f"/conversations/audio/{identifier}.wav"
                downloading = asyncio.create_task(asyncio.to_thread(fetch, panel.port, path))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    status, _, listing = await asyncio.wait_for(
                        asyncio.to_thread(fetch, panel.port, "/conversations"), 1,
                    )
                    assert status == 200 and identifier.encode() in listing
                finally:
                    release.set()
                status, _, content = await downloading
                assert status == 200 and len(content) == 80044
                assert len(counts) >= 2 and max(counts) <= 65536
                with pytest.raises(OSError):
                    os.fstat(opened[-1])
                # A new safe-open may reuse this now-closed descriptor number.
                opened.clear()

                entered.clear()
                release.clear()
                connection = http.client.HTTPConnection("127.0.0.1", panel.port, timeout=3)
                try:
                    await asyncio.to_thread(connection.request, "GET", path)
                    response = await asyncio.to_thread(connection.getresponse)
                    assert response.status == 200
                    assert await asyncio.to_thread(entered.wait, 3)
                    response.close()
                    connection.close()
                finally:
                    release.set()
                    connection.close()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        os.fstat(opened[-1])
                    except OSError:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("disconnected audio descriptor leaked")
        finally:
            release.set()
            assert await archive.close()
    asyncio.run(scenario())


def test_transcript_pages_preserve_actor_tool_partial_evidence_and_canonical_pagination(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = TranscriptConfig(tmp_path / "text")
        writer = TranscriptWriter(config)
        ledger = ConversationTranscript(writer)
        session_ids: set[str] = set()
        for index in range(26):
            session_ids.add(ledger.start_session())
            ledger.input(f"OTHER-SESSION-SECRET-{index}")
            ledger.end_session()
        session_ids.add(ledger.start_session())
        identity = ledger.session_identity
        assert identity is not None
        run, session = identity
        ledger.input("Vraag <unsafe>")
        for index in range(105):
            ledger.output(f"GEN-{index:03d}")
        origin = ledger.tool_call_origin()
        ledger.tool_call(origin, "call1", "inspect", {"argument": "<img src=x>"})
        ledger.tool_result(origin, "call1", "inspect", {"result": "<script>tool</script>"}, "cancelled")
        ledger.end_session()
        assert await writer.close()
        async with serving(tmp_path, transcripts=TranscriptBrowser(config)) as panel:
            target = "/conversations"
            listing = ""
            for _ in range(5):
                status, _, content = await asyncio.to_thread(fetch, panel.port, target)
                assert status == 200
                text = content.decode()
                listing += text
                links = re.findall(r'href="([^"]*text_cursor=[^"]*)"', text)
                if not links:
                    break
                target = unescape(links[0])
            else:
                raise AssertionError("session pagination did not terminate")
            assert all(identifier in listing for identifier in session_ids)
            base = f"/conversations/transcripts/{run}/{session}"
            target, details, pages = base, "", 0
            for _ in range(5):
                status, _, content = await asyncio.to_thread(fetch, panel.port, target)
                assert status == 200
                text = content.decode()
                assert text.count("<article>") <= 100
                details += text
                pages += 1
                links = re.findall(r'href="([^"]*\?cursor=[^"]*)"', text)
                if not links:
                    break
                target = unescape(links[0])
            else:
                raise AssertionError("event pagination did not terminate")
            assert pages >= 2
            assert all(f"GEN-{index:03d}" in details for index in range(105))
            assert "OTHER-SESSION-SECRET" not in details
            assert "&lt;unsafe&gt;" in details and "&lt;script&gt;tool&lt;/script&gt;" in details
            assert "<script>" not in details and "<img src=x>" not in details
            assert "cancelled" in details and "unfinished" in details
            assert "generated_not_heard" in details and "timestamp_utc" in details
            status, _, content = await asyncio.to_thread(
                fetch, panel.port, f"/conversations/transcripts/{run}/{'f' * 32}",
            )
            assert status in {200, 404}
            assert b"GEN-" not in content and b"OTHER-SESSION-SECRET" not in content
            status, _, _ = await asyncio.to_thread(fetch, panel.port, base + "?cursor=../../.env")
            assert status == 400
    asyncio.run(scenario())


def test_active_audio_is_unavailable_but_linked_transcript_and_disable_partial_are_honest(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        writer = TranscriptWriter(TranscriptConfig(tmp_path / "text"))
        ledger = ConversationTranscript(writer)
        ledger.start_session()
        identity = ledger.session_identity
        assert identity is not None
        run, session = identity
        ledger.input("Bestaande tekst")
        ledger.end_session()
        assert await writer.close()
        try:
            assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
            origin = time.monotonic_ns()
            identifier = archive.begin("b" * 32, started_at_ns=origin, timestamp_utc="2026-11-16T09:00:00Z")
            assert identifier is not None
            archive.bind_transcript(identifier, run, session)
            archive.capture_input(b"\x01\x00\x02\x00", origin)
            async with serving(
                tmp_path, recordings=archive, transcripts=TranscriptBrowser(TranscriptConfig(tmp_path / "text")),
            ) as panel:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    metadata = await asyncio.to_thread(archive.recording, identifier)
                    if metadata and metadata.get("transcript_session_id") == session:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("real archive did not publish linked active metadata")
                target = f"/conversations/recordings/{identifier}"
                status, _, content = await asyncio.to_thread(fetch, panel.port, target)
                assert status == 200 and b"<audio " not in content
                assert f"/conversations/transcripts/{run}/{session}".encode() in content
                audio_path = f"/conversations/audio/{identifier}.wav"
                status, _, content = await asyncio.to_thread(fetch, panel.port, audio_path)
                assert status == 404 and not content.startswith(b"RIFF")
                assert archive.set_enabled(False, str(archive.snapshot()["revision"]))["status"] == "ok"
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    metadata = await asyncio.to_thread(archive.recording, identifier)
                    if metadata and metadata.get("has_audio"):
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("disable did not finalize retained partial audio")
                assert metadata["complete"] is False and metadata["outcome"] == "disabled"
                status, _, content = await asyncio.to_thread(fetch, panel.port, audio_path)
                assert status == 200
                with wave.open(io.BytesIO(content), "rb") as audio:
                    assert audio.readframes(2) == b"\x01\x00\x00\x00\x02\x00\x00\x00"
        finally:
            assert await archive.close()
    asyncio.run(scenario())
