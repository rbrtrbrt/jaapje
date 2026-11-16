"""Public archive failure paths must not leak private open audio descriptors."""

import asyncio
import errno
import os

import pytest
from test_admin_conversations import recorded

from jaapje.conversation_archive import ArchiveConfig, ConversationArchive


def test_audio_validation_read_failure_returns_unavailable_and_closes_the_audio_descriptor(
    tmp_path, monkeypatch
):
    async def scenario():
        archive = ConversationArchive(ArchiveConfig(tmp_path / "audio"))
        assert await asyncio.to_thread(archive.wait_ready)
        try:
            identifier = await recorded(archive)
            available = await asyncio.to_thread(archive.open_audio, identifier)
            assert available is not None
            os.close(available.fd)
            failed_descriptors = []

            def fail_read(fd, count, offset):
                failed_descriptors.append(fd)
                raise OSError(errno.EIO, "isolated read failure")

            with monkeypatch.context() as patch:
                patch.setattr(os, "pread", fail_read)
                assert await asyncio.to_thread(archive.open_audio, identifier) is None
            assert failed_descriptors, "The failure must reach actual WAV validation"
            for descriptor in failed_descriptors:
                with pytest.raises(OSError) as closed:
                    os.fstat(descriptor)
                assert closed.value.errno == errno.EBADF
        finally:
            assert await archive.close()

    asyncio.run(scenario())
