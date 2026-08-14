from pathlib import Path

import pytest
from dotenv import dotenv_values

from jaapje.calibration import (
    GATE_THRESHOLD_ENV_KEY,
    parse_session_log,
    write_gate_threshold,
)
from jaapje.config import ConfigurationError


class TestWriteGateThreshold:
    def test_round_trips_through_dotenv(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text("GEMINI_API_KEY=secret\n")

        write_gate_threshold(env_path, -31.5)

        values = dotenv_values(env_path)
        assert values[GATE_THRESHOLD_ENV_KEY] == "-31.50"
        assert values["GEMINI_API_KEY"] == "secret"  # untouched

    def test_overwrites_a_previous_calibration(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text(f"{GATE_THRESHOLD_ENV_KEY}=-26.00\n")

        write_gate_threshold(env_path, -33.0)

        assert dotenv_values(env_path)[GATE_THRESHOLD_ENV_KEY] == "-33.00"

    def test_rejects_an_out_of_range_threshold_without_writing(self, tmp_path: Path) -> None:
        env_path = tmp_path / ".env"
        env_path.write_text("GEMINI_API_KEY=secret\n")

        with pytest.raises(ConfigurationError):
            write_gate_threshold(env_path, 5.0)  # above 0dBFS, GateConfig rejects it

        assert dotenv_values(env_path) == {"GEMINI_API_KEY": "secret"}


# A representative excerpt of a real captured session (2026-08-14, this
# project's own first live C1 pass), hand-assembled into the chronological
# order calibrate.py's unbuffered+merged subprocess capture will actually
# produce. The real captured file (taken without PYTHONUNBUFFERED) had the
# print()-based 🎤/🤖 block and the logger block arrive as two separate,
# non-interleaved chunks — exactly the ordering hazard calibrate.py's
# PYTHONUNBUFFERED=1 + merged-stderr launch exists to prevent. This fixture
# reflects the corrected ordering, using the real transcript text/timings.
SAMPLE_LOG = """\
2026-08-14 10:02:06,524 [jaapje.agent] INFO: [Jaapje] Live sessie starten...
2026-08-14 10:02:06,923 [jaapje.agent] INFO: [Jaapje] Verbonden met Gemini Live
2026-08-14 10:02:06,926 [jaapje.agent] INFO: [Mic] Stream gestart

🎤 Jij: Kun je mij vertellen wie de eh belangrijkste premiers van Nederland waren gedurende de 20e eeuw? En beschrijf waarom.
🤖 Jaapje: Zeker, er
🤖 Jaapje:  zijn
🤖 Jaapje:  een paar
🤖 Jaapje:  premiers
🤖 Jaapje:  geweest.
2026-08-14 10:02:47,574 [jaapje.agent] INFO: [Barge-in] Spraak bevestigd na 280ms; pre-roll vrijgegeven
2026-08-14 10:02:48,036 [jaapje.agent] INFO: [Jaapje] Onderbroken (19.09s in burst)
2026-08-14 10:02:50,330 [jaapje.agent] INFO: [Jaapje] Gebruiker zei: Wacht even, Trousse was geen premier.
🎤 Jij: Wacht even, Trousse was geen premier.
🤖 Jaapje: Scherp opgemerkt!
🤖 Jaapje:  Daar heb
🤖 Jaapje:  je gelijk
🤖 Jaapje:  in.
2026-08-14 10:03:24,765 [jaapje.agent] INFO: [Barge-in] Spraak bevestigd na 280ms; pre-roll vrijgegeven
2026-08-14 10:03:25,159 [jaapje.agent] INFO: [Jaapje] Onderbroken (16.46s in burst)
2026-08-14 10:03:28,524 [jaapje.agent] INFO: [Jaapje] Gebruiker zei: Was was wem gucken wichtiger als Joop.nl?
🎤 Jij: Was was wem gucken wichtiger als Joop.nl?
"""


class TestParseSessionLog:
    def test_merges_fragmented_assistant_replies_into_one_line_per_turn(self) -> None:
        # Gemini Live streams the assistant's reply as dozens of small
        # print()-per-fragment calls (confirmed live) — each should collapse
        # into a single transcript line, not one entry per fragment.
        log = parse_session_log(SAMPLE_LOG)

        assert log.transcript == (
            "🎤 Jij: Kun je mij vertellen wie de eh belangrijkste premiers van "
            "Nederland waren gedurende de 20e eeuw? En beschrijf waarom.",
            "🤖 Jaapje: Zeker, er zijn een paar premiers geweest.",
            "🎤 Jij: Wacht even, Trousse was geen premier.",
            "🤖 Jaapje: Scherp opgemerkt! Daar heb je gelijk in.",
            "🎤 Jij: Was was wem gucken wichtiger als Joop.nl?",
        )

    def test_does_not_double_count_the_logger_gebruiker_zei_line(self) -> None:
        # Every "🎤 Jij:" print has a matching logger.info("Gebruiker zei: ...")
        # call right next to it in agent.py — the parser must only count one.
        log = parse_session_log(SAMPLE_LOG)

        user_lines = [line for line in log.transcript if line.startswith("🎤 Jij:")]
        assert len(user_lines) == 3

    def test_extracts_interrupt_timing_and_the_utterance_that_followed(self) -> None:
        log = parse_session_log(SAMPLE_LOG)

        assert len(log.interrupts) == 2
        assert log.interrupts[0].seconds_in_burst == pytest.approx(19.09)
        assert log.interrupts[0].nearby_transcript == "Wacht even, Trousse was geen premier."
        assert log.interrupts[1].seconds_in_burst == pytest.approx(16.46)
        assert log.interrupts[1].nearby_transcript == "Was was wem gucken wichtiger als Joop.nl?"

    def test_interrupt_without_burst_timing_has_none_seconds(self) -> None:
        # agent.py logs bare "Onderbroken" (no parenthetical) when
        # seconds_since_playback_start() returns None.
        log = parse_session_log(
            "2026-08-14 10:00:00,000 [jaapje.agent] INFO: [Jaapje] Onderbroken\n"
            "🎤 Jij: was mij\n"
        )

        assert len(log.interrupts) == 1
        assert log.interrupts[0].seconds_in_burst is None
        assert log.interrupts[0].nearby_transcript == "was mij"

    def test_interrupt_with_no_following_user_line_has_none_nearby_transcript(self) -> None:
        log = parse_session_log(
            "2026-08-14 10:00:00,000 [jaapje.agent] INFO: [Jaapje] Onderbroken (5.00s in burst)\n"
        )

        assert len(log.interrupts) == 1
        assert log.interrupts[0].nearby_transcript is None

    def test_empty_log_produces_an_empty_session(self) -> None:
        log = parse_session_log("")

        assert log.transcript == ()
        assert log.interrupts == ()

    def test_ignores_unrelated_log_noise(self) -> None:
        log = parse_session_log(
            "ALSA lib pcm.c:2722:(snd_pcm_open_noupdate) Unknown PCM cards.pcm.modem\n"
            "2026-08-14 10:00:00,000 [jaapje.agent] INFO: [Mic] Stream gestart\n"
            "🎤 Jij: hallo\n"
        )

        assert log.transcript == ("🎤 Jij: hallo",)
        assert log.interrupts == ()
