"""Exercise the shipped Jo Jaapje model without opening any audio devices."""

import wave
from collections.abc import Iterator
from pathlib import Path

import pytest

from jaapje.wake_word import LiveKitWakeWordDetector

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "wakeword-training" / "jo_jaapje.onnx"
FIXTURES = ROOT / "tests" / "fixtures" / "wake_word"
RECORDINGS = ROOT / "recordings"
POSITIVES = [FIXTURES / f"jo_jaapje_synthetic_{i}.wav" for i in (1, 2, 3)]
NEGATIVES = [
    RECORDINGS / f"jaapje_user1_20260620_{stamp}.wav"
    for stamp in (155642, 155646, 155650, 155654, 155658, 155703, 155707, 155711, 155715, 155719)
] + [RECORDINGS / "noise" / f"noise_{source}_01.wav" for source in ("radio", "tv")]
THRESHOLD = 0.80


@pytest.fixture(scope="module")
def model() -> Iterator[LiveKitWakeWordDetector]:
    detector = LiveKitWakeWordDetector(MODEL)
    yield detector
    detector.close()


@pytest.fixture
def detector(model: LiveKitWakeWordDetector) -> LiveKitWakeWordDetector:
    model.reset()
    return model


def _clip(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16_000, 1, 2)
        pcm = wav.readframes(wav.getnframes())
    silence = bytes(16_000 * 2)
    return b"".join((silence, pcm, silence))


def _scores(detector: LiveKitWakeWordDetector, pcm: bytes, frame_ms: int = 40) -> list[float]:
    frame_bytes = 16_000 * frame_ms // 1000 * 2
    scores: list[float] = []
    for start in range(0, len(pcm), frame_bytes):
        keyword = detector.process(pcm[start : start + frame_bytes])
        assert keyword == (0 if detector.last_score >= THRESHOLD else -1)
        scores.append(detector.last_score)
    return scores


@pytest.mark.parametrize("path", POSITIVES, ids=lambda path: path.stem)
def test_jo_jaapje_wakes(detector: LiveKitWakeWordDetector, path: Path) -> None:
    assert max(_scores(detector, _clip(path))) >= THRESHOLD


@pytest.mark.parametrize("path", NEGATIVES, ids=lambda path: path.stem)
def test_jaapje_alone_and_background_noise_do_not_wake(
    detector: LiveKitWakeWordDetector, path: Path
) -> None:
    assert max(_scores(detector, _clip(path))) < THRESHOLD


def test_listener_and_model_frame_sizes_give_same_peak(detector: LiveKitWakeWordDetector) -> None:
    pcm = _clip(POSITIVES[0])
    listener_peak = max(_scores(detector, pcm, frame_ms=40))
    detector.reset()
    assert max(_scores(detector, pcm, frame_ms=80)) == pytest.approx(listener_peak)


def test_reset_reproduces_streaming_scores(detector: LiveKitWakeWordDetector) -> None:
    pcm = _clip(POSITIVES[0])
    first = _scores(detector, pcm)
    detector.reset()
    assert _scores(detector, pcm) == pytest.approx(first)


def test_missing_model_fails_at_startup(tmp_path: Path) -> None:
    missing = tmp_path / "missing.onnx"
    with pytest.raises(FileNotFoundError) as error:
        LiveKitWakeWordDetector(missing)
    assert str(missing) in str(error.value)
