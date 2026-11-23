"""Private atomic resolved music plans; never search or rebind a restored source."""

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast


class PlanError(Exception):
    """A durable plan is unreadable or could not be checkpointed."""


@dataclass(frozen=True, slots=True)
class PlannedTrack:
    item_id: str
    track_id: str
    album_id: str
    recording_id: str | None
    album: str
    work: str | None
    title: str
    codec: str
    duration: float
    selection: str = ""
    selection_kind: str = "track"
    warning_required: bool = False


@dataclass(frozen=True, slots=True)
class Plan:
    tracks: tuple[PlannedTrack, ...] = ()
    index: int = 0
    frame: int = 0
    level: int = 50
    ended: bool = False


class PlanStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Plan:
        try:
            raw: object = json.loads(self.path.read_bytes())
            if not isinstance(raw, dict):
                raise ValueError("not an object")
            data = cast(dict[str, object], raw)
            if data.get("version") != 1:
                raise ValueError("unsupported version")
            values = data["tracks"]
            if not isinstance(values, list):
                raise ValueError("tracks must be a list")
            tracks: list[PlannedTrack] = []
            for value in cast(list[object], values):
                if not isinstance(value, dict):
                    raise ValueError("invalid track")
                row = cast(dict[str, object], value)
                for field in ("item_id", "track_id", "album_id", "album", "title", "codec", "selection", "selection_kind"):
                    if not isinstance(row.get(field), str):
                        raise ValueError(f"invalid {field}")
                for field in ("recording_id", "work"):
                    if row.get(field) is not None and not isinstance(row[field], str):
                        raise ValueError(f"invalid {field}")
                if type(row.get("warning_required", False)) is not bool:
                    raise ValueError("invalid warning requirement")
                duration = row.get("duration")
                if type(duration) not in (int, float) or not math.isfinite(cast(float, duration)) or cast(float, duration) < 0:
                    raise ValueError("invalid duration")
                tracks.append(PlannedTrack(**cast(dict[str, object], row)))  # type: ignore[arg-type]
            index, frame, level = data["index"], data["frame"], data["level"]
            if any(type(value) is not int for value in (index, frame, level)):
                raise ValueError("invalid position/level")
            index, frame, level = cast(int, index), cast(int, frame), cast(int, level)
            if index < 0 or index >= max(1, len(tracks)) or frame < 0 or not 0 <= level <= 100:
                raise ValueError("position/level out of range")
            ended = data.get("ended", False)
            if type(ended) is not bool:
                raise ValueError("invalid end state")
            return Plan(tuple(tracks), index, frame, level, ended)
        except FileNotFoundError:
            return Plan()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise PlanError("Het bewaarde muziekplan is niet leesbaar; laat de beheerder het herstellen.") from exc

    def save(self, plan: Plan) -> None:
        temporary: str | None = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps({"version": 1, **asdict(plan)}, ensure_ascii=False).encode() + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            raise PlanError("Ik kan de muziekpositie niet bewaren; de muziek blijft gepauzeerd.") from exc
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
