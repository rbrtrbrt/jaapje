import sys
from array import array

import pytest

from jaapje.metrics import analyze_echo


def pcm(values: list[int]) -> bytes:
    result = array("h", values)
    if sys.byteorder != "little":
        result.byteswap()
    return result.tobytes()


class TestEchoMetrics:
    def test_reports_echo_above_baseline(self) -> None:
        rate = 1000
        silence = [10, -10] * 500
        played = [4000, -4000] * 1500
        capture = silence + [1000, -1000] * 1500
        playback = [0] * len(silence) + played
        result = analyze_echo(pcm(capture), pcm(playback), sample_rate=rate)
        assert result.playback_start_seconds == pytest.approx(1.0)
        assert result.echo_margin_db > 30
        assert result.steady_echo_margin_db == pytest.approx(result.echo_margin_db)

    def test_rejects_probe_without_playback(self) -> None:
        with pytest.raises(ValueError, match="no active audio"):
            analyze_echo(pcm([0] * 1000), pcm([0] * 1000), sample_rate=1000)
