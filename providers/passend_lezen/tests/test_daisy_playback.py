"""Source-time DAISY clip mapping at the immutable manifest seam."""

import json
import wave
from pathlib import Path

import pytest

from providers.passend_lezen.module.daisy_playback import load_timeline
from providers.passend_lezen.module.ports import PlayableMedia


@pytest.mark.parametrize("schema", [1, 2])
def test_multi_file_nonzero_clips_map_precise_selected_range(tmp_path: Path, schema: int) -> None:
    (tmp_path / "one.mp3").write_bytes(b"one")
    (tmp_path / "two.mp3").write_bytes(b"two")
    manifest: dict[str, object] = {"schema": schema, "source_version": "synthetic", "duration_seconds": 8, "nodes": [], "clips": [
        {"file": "one.mp3", "clip_begin": 10, "clip_end": 13, "source_start": 0, "source_end": 3},
        {"file": "two.mp3", "clip_begin": 4, "clip_end": 9, "source_start": 3, "source_end": 8}]}
    files: tuple[str, ...] = ("one.mp3", "two.mp3", "daisy-playback.json")
    if schema == 1:
        (tmp_path / "original.zip").write_bytes(b"unchanged-watermark")
        manifest["archive"] = "original.zip"
        files += ("original.zip",)
    (tmp_path / "daisy-playback.json").write_text(json.dumps(manifest))
    media = PlayableMedia("book", tmp_path, files, 8, "book")
    timeline = load_timeline(media)
    selected = timeline.ranges(2, 5)
    assert [(part.path.name, part.begin, part.end, part.source_start) for part in selected] == [("one.mp3", 12, 13, 2), ("two.mp3", 4, 6, 3)]
    (tmp_path / "two.mp3").unlink()
    with pytest.raises(ValueError):
        load_timeline(media)


@pytest.mark.parametrize(("changes", "include_zip"), [
    ({"schema": 1}, True),
    ({"schema": 1, "archive": "missing.zip"}, True),
    ({"schema": 1, "archive": "one.mp3"}, False),
    ({"schema": True, "archive": "original.ZIP"}, True),
    ({"schema": 2.0}, False),
    ({"schema": 3}, False),
    ({"archive": None}, False),
    ({"archive": "original.ZIP"}, True),
    ({}, True),
    ({"source_version": ""}, False),
    ({"source_version": 1}, False),
    ({"nodes": None}, False),
    ({"unexpected": "field"}, False),
])
def test_manifest_schema_and_archive_must_agree(tmp_path: Path, changes: dict[str, object], include_zip: bool) -> None:
    (tmp_path / "one.mp3").write_bytes(b"one")
    files: tuple[str, ...] = ("one.mp3", "daisy-playback.json")
    if include_zip:
        (tmp_path / "original.ZIP").write_bytes(b"zip")
        files += ("original.ZIP",)
    manifest = {"schema": 2, "source_version": "v", "duration_seconds": 1, "nodes": [],
                "clips": [{"file": "one.mp3", "clip_begin": 0, "clip_end": 1, "source_start": 0, "source_end": 1}],
                **changes}
    (tmp_path / "daisy-playback.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="invalid_manifest"):
        load_timeline(PlayableMedia("book", tmp_path, files, 1, "book"))


def test_manifest_gaps_and_path_escape_are_unplayable(tmp_path: Path) -> None:
    (tmp_path / "original.zip").write_bytes(b"zip")
    (tmp_path / "daisy-playback.json").write_text(json.dumps({"schema": 1, "archive": "original.zip", "source_version": "v", "duration_seconds": 1, "nodes": [], "clips": [{"file": "../escape.mp3", "clip_begin": 0, "clip_end": 1, "source_start": 1, "source_end": 2}]}))
    with pytest.raises(ValueError):
        load_timeline(PlayableMedia("book", tmp_path, ("original.zip", "daisy-playback.json"), 1, "book"))


@pytest.mark.parametrize("corruption", ["duration", "truncated"])
def test_insufficient_article_wav_is_rejected_before_output(tmp_path: Path, corruption: str) -> None:
    path = tmp_path / "article.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * 16000)
    if corruption == "truncated":
        with path.open("r+b") as stream:
            stream.truncate(100)
    with pytest.raises(ValueError):
        load_timeline(PlayableMedia("article", tmp_path, ("article.wav",),
                                    2 if corruption == "duration" else 1, "newspaper"))
