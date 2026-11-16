import asyncio
from html.parser import HTMLParser

from test_admin_conversations import fetch, serving

from jaapje.transcript import (
    ConversationTranscript,
    TranscriptBrowser,
    TranscriptConfig,
    TranscriptWriter,
)


class VisibleArticles(HTMLParser):
    def __init__(self):
        super().__init__()
        self.articles = []
        self.current = None
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.current = []
        if tag == "details" and not any(name == "open" for name, _ in attrs):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag == "details" and self.hidden:
            self.hidden -= 1
        if tag == "article" and self.current is not None:
            self.articles.append(" ".join(self.current))
            self.current = None

    def handle_data(self, data):
        if self.current is not None and not self.hidden and data.strip():
            self.current.append(data.strip())


def test_caregiver_can_read_speech_in_order_without_expanding_technical_records(tmp_path):
    async def scenario():
        config = TranscriptConfig(tmp_path / "text")
        writer = TranscriptWriter(config)
        ledger = ConversationTranscript(writer)
        ledger.start_session()
        identity = ledger.session_identity
        assert identity is not None
        ledger.input("Jaapje, welke krant is dit <privé>?")
        ledger.output("Dit is Trouw.")
        ledger.interrupt()
        ledger.rendered("interrupted")
        ledger.end_session()
        assert await writer.close()
        browser = TranscriptBrowser(config)
        try:
            async with serving(tmp_path, transcripts=browser) as panel:
                status, _, body = await asyncio.to_thread(
                    fetch, panel.port, f"/conversations/transcripts/{identity[0]}/{identity[1]}"
                )
                assert status == 200
                parsed = VisibleArticles()
                parsed.feed(body.decode())
                speech = [text for text in parsed.articles if "Jaapje, welke" in text or "Dit is Trouw." in text]
                assert len(speech) == 2
                assert "Gebruiker" in speech[0] and "Jaapje, welke krant is dit <privé>?" in speech[0]
                assert "Jaapje" in speech[1] and "Dit is Trouw." in speech[1]
                assert all("schema_version" not in text and "caused_by_turn_id" not in text for text in speech)
                assert b"generated_not_heard" in body and b"interrupted" in body
                assert b"&lt;priv" in body and b"<priv" not in body
        finally:
            browser.close()

    asyncio.run(scenario())
