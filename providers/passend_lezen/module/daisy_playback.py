"""Read ZIP-free DAISY manifests and legacy manifests with a retained archive.

Source time is cumulative SMIL clip time, never raw MP3 time. The player gates
decoding on MP3 validation independently of this structural check.
No page/phrase alignment is inferred from labels. The provider owns node lookup.
"""
from __future__ import annotations

import json
import math
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .ports import PlayableMedia

_MANIFEST_FIELDS = frozenset({"schema", "source_version", "duration_seconds", "clips", "nodes"})
_CLIP_FIELDS = frozenset({"file", "clip_begin", "clip_end", "source_start", "source_end"})


@dataclass(frozen=True, slots=True)
class Clip:
    path: Path
    begin: float
    end: float
    source_start: float


@dataclass(frozen=True, slots=True)
class Timeline:
    clips: tuple[Clip, ...]
    duration: float
    identities: tuple[tuple[Path, tuple[int, int, int, int, int]], ...]

    def unchanged(self) -> bool:
        try:
            return all(not path.is_symlink() and _identity(path) == expected for path, expected in self.identities)
        except OSError:
            return False

    def ranges(self, start: float, end: float) -> tuple[Clip, ...]:
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start <= end <= self.duration:
            raise ValueError("invalid_source_range")
        result: list[Clip] = []
        for clip in self.clips:
            clip_end = clip.source_start + clip.end - clip.begin
            left, right = max(start, clip.source_start), min(end, clip_end)
            if left < right:
                result.append(Clip(clip.path, clip.begin + left - clip.source_start,
                                   clip.begin + right - clip.source_start, left))
        return tuple(result)


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("invalid_manifest_number")
    return float(value)


def load_timeline(media: PlayableMedia) -> Timeline:
    """Require all published files, contiguous source ranges and confined flat paths."""
    try:
        if media.path.is_symlink() or not media.path.is_dir():
            raise ValueError("unsafe_artifact")
        duration = _number(media.duration_seconds)
        if duration <= 0 or not media.files or len(set(media.files)) != len(media.files):
            raise ValueError("invalid_artifact")
        files: dict[str, Path] = {}
        for name in media.files:
            path = media.path / name
            if Path(name).name != name or name in ("", ".", "..") or path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError("missing_or_unsafe_asset")
            files[name] = path
        identities = tuple((path, _identity(path)) for path in files.values())
        if media.kind == "newspaper":
            audio = [path for name, path in files.items() if name.endswith(".wav")]
            if len(audio) != 1:
                raise ValueError("missing_article_audio")
            try:
                with wave.open(str(audio[0]), "rb") as wav:
                    frames = wav.getnframes()
                    frame_bytes = wav.getnchannels() * wav.getsampwidth()
                    if not frames or abs(frames / wav.getframerate() - duration) > .001:
                        raise ValueError("incomplete_article_audio")
                    wav.setpos(frames - 1)
                    if len(wav.readframes(1)) != frame_bytes:
                        raise ValueError("truncated_article_audio")
            except (wave.Error, EOFError) as exc:
                raise ValueError("invalid_article_audio") from exc
            return Timeline((Clip(audio[0], 0, duration, 0),), duration, identities)
        manifest = files.get("daisy-playback.json")
        if manifest is None or manifest.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("missing_manifest")
        raw: object = json.loads(manifest.read_bytes())
        if not isinstance(raw, dict):
            raise ValueError("invalid_manifest")
        data = cast(dict[str, Any], raw)
        schema = data.get("schema")
        version = data.get("source_version")
        if (type(schema) is not int or schema not in (1, 2)
                or not isinstance(version, str) or not version.strip()
                or abs(_number(data.get("duration_seconds")) - duration) > .001):
            raise ValueError("invalid_manifest")
        if schema == 1:
            archive = data.get("archive")
            if not isinstance(archive, str) or archive not in files or not archive.lower().endswith(".zip"):
                raise ValueError("invalid_manifest")
        elif (data.keys() != _MANIFEST_FIELDS or not isinstance(data["nodes"], list)
              or any(name.lower().endswith(".zip") for name in files)):
            raise ValueError("invalid_manifest")
        raw_clips = data.get("clips")
        if not isinstance(raw_clips, list) or not raw_clips:
            raise ValueError("missing_clips")
        clips: list[Clip] = []
        cursor = 0.0
        for raw_clip in cast(list[object], raw_clips):
            if not isinstance(raw_clip, dict):
                raise ValueError("invalid_clip")
            item = cast(dict[str, Any], raw_clip)
            if schema == 2 and item.keys() != _CLIP_FIELDS:
                raise ValueError("invalid_clip")
            name = item.get("file")
            if not isinstance(name, str) or name not in files or not name.lower().endswith(".mp3"):
                raise ValueError("missing_clip_asset")
            begin, end = _number(item.get("clip_begin")), _number(item.get("clip_end"))
            start, stop = _number(item.get("source_start")), _number(item.get("source_end"))
            if begin < 0 or end <= begin or abs(start - cursor) > .00001 or abs((stop - start) - (end - begin)) > .00001:
                raise ValueError("noncontiguous_clip")
            clips.append(Clip(files[name], begin, end, start))
            cursor = stop
        if abs(cursor - duration) > .001:
            raise ValueError("incomplete_manifest")
        return Timeline(tuple(clips), duration, identities)
    except (OSError, TypeError, KeyError, UnicodeError) as exc:
        raise ValueError("unreadable_artifact") from exc
