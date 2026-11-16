import asyncio
from dataclasses import dataclass

import pytest

from jaapje.config import ConfigurationError, ContentConfig
from jaapje.content_host import ContentHost, ContentKind, StartOutcome
from jaapje.content_runtime import ProviderHostAdapter, open_content
from providers.passend_lezen.module.contracts import PLError, Unavailable


@dataclass
class LocalPlayer:
    kind: ContentKind = ContentKind.BOOK
    playing: bool = False
    starts: int = 0

    def is_playing(self):
        return self.playing

    def has_resumable(self):
        return True

    def pause(self):
        self.playing = False

    def resume(self):
        self.playing = True
        self.starts += 1

    def snapshot(self):
        return {"state": "playing" if self.playing else "paused"}


def test_provider_start_without_trusted_activation_leaves_current_audio_unchanged():
    host = ContentHost()
    player = LocalPlayer(playing=True)
    host.register(player)
    adapter = ProviderHostAdapter(host)
    with pytest.raises(PLError):
        adapter.request_start("book", None)
    assert player.playing
    assert player.starts == 0
    assert host.activation is None


def test_provider_ticket_starts_exact_source_only_after_activation_teardown():
    host = ContentHost()
    player = LocalPlayer()
    host.register(player)
    activation = host.begin_activation()
    adapter = ProviderHostAdapter(host)
    ticket = adapter.request_start("book", activation)
    assert ticket.commit(player.resume) == "deferred"
    assert player.starts == 0
    host.end_activation(activation)
    assert player.playing
    assert player.starts == 1
    assert host.focus == ContentKind.BOOK


def test_provider_pause_invalidates_pending_start_and_preserves_paused_plan():
    host = ContentHost()
    player = LocalPlayer()
    host.register(player)
    activation = host.begin_activation()
    adapter = ProviderHostAdapter(host)
    ticket = adapter.request_start("book", activation)
    assert ticket.commit(player.resume) == "deferred"
    adapter.pause("book")
    assert not ticket.valid
    host.end_activation(activation)
    assert not player.playing
    assert player.starts == 0
    assert player.has_resumable()


def test_missing_required_mount_refuses_content_before_storage_or_audio_effects(tmp_path):
    config = ContentConfig(
        data_dir=tmp_path / "state",
        storage_mount=tmp_path,
        music_root=tmp_path / "library",
    )
    with pytest.raises(ConfigurationError, match="SSD"):
        asyncio.run(
            open_content(
                config, hal=object(), host=ContentHost(), memory=object(),
                api_key="not-used",
            )
        )
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("error", [
    Unavailable("publication_voice_mismatch"),
    PLError("output_unavailable", "De uitvoer is niet beschikbaar.", reason="device_missing"),
])
def test_deferred_provider_refusal_reports_failed_start_without_escaping_activation_end(error):
    host = ContentHost()
    player = LocalPlayer()
    host.register(player)
    activation = host.begin_activation()
    ticket = ProviderHostAdapter(host).request_start("book", activation)

    def refuse():
        raise error

    assert ticket.commit(refuse) == "deferred"
    assert host.end_activation(activation) == StartOutcome.FAILED
    assert host.activation is None
    assert not player.playing and player.starts == 0
    assert host.focus is None
    assert host.background()[-1].message == error.reason


def test_deferred_provider_unexpected_failure_is_not_disguised_as_unavailability():
    host = ContentHost()
    host.register(LocalPlayer())
    activation = host.begin_activation()
    ticket = ProviderHostAdapter(host).request_start("book", activation)

    def fail():
        raise RuntimeError("unexpected internal fault")

    assert ticket.commit(fail) == "deferred"
    with pytest.raises(RuntimeError, match="unexpected internal fault"):
        host.end_activation(activation)
