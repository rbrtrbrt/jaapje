import pytest
from test_content_host import rig

from jaapje.announcements import AnnouncementKind
from jaapje.content_host import ContentKind, StartOutcome


@pytest.mark.parametrize('receipt', ['missing', 'failed', 'stale', 'rendered'])
def test_required_music_warning_must_render_for_current_ticket_before_content_start(receipt):
    host, _, music = rig()
    activation = host.begin_activation()
    ticket = host.request_start(ContentKind.MUSIC, activation)
    ticket.require_announcement(AnnouncementKind.MUSIC_INCOMPLETE)
    assert ticket.commit(music.start) is StartOutcome.DEFERRED
    assert host.pending_announcements(activation) == ((ticket, AnnouncementKind.MUSIC_INCOMPLETE),)
    if receipt == 'failed':
        host.announcement_rendered(ticket, AnnouncementKind.MUSIC_INCOMPLETE, success=False)
    elif receipt == 'stale':
        host.pause()
        host.announcement_rendered(ticket, AnnouncementKind.MUSIC_INCOMPLETE, success=True)
    elif receipt == 'rendered':
        host.announcement_rendered(ticket, AnnouncementKind.MUSIC_INCOMPLETE, success=True)
    outcome = host.end_activation(activation)
    assert music.events == (['start'] if receipt == 'rendered' else [])
    assert outcome is (StartOutcome.STARTED if receipt == 'rendered' else StartOutcome.STALE)


def test_stale_activation_start_request_cannot_invalidate_current_committed_start():
    host, book, music = rig()
    old = host.begin_activation()
    host.end_activation(old)
    current = host.begin_activation()
    ticket = host.request_start(ContentKind.MUSIC, current)
    ticket.commit(music.start)
    stale = host.request_start(ContentKind.BOOK, old)
    assert stale.commit(book.start) is StartOutcome.STALE
    assert host.end_activation(current) is StartOutcome.STARTED
    assert music.events == ['start'] and book.events == []


def test_explicit_source_selection_forfeits_volume_only_music_resume():
    host, _, music = rig(music_playing=True)
    activation = host.begin_activation()
    host.resume_after_volume_only(activation)
    host.select(ContentKind.BOOK)
    host.end_activation(activation)
    assert music.events == ['pause']
    assert host.focus is ContentKind.BOOK
