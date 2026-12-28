"""Validation and atomic publication of complete personal DAISY 2.02 ZIP packages.

The archive is kept byte-for-byte (including its personal watermark); validation only
reads it. Only a package whose every CRC, NCC/SMIL reference and MP3 member checks out
is published, under a content-addressed read-only name in a caller-owned private directory.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import unquote
from xml.etree import ElementTree

from selectolax.parser import HTMLParser

from .source_models import DaisyArtifact, SourceError, StorageError

_MAX_MEMBER_BYTES = 8 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 20_000
_MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024 * 1024
_DECODE_TIMEOUT_SECONDS = 300


def _invalid(reason: str) -> SourceError:
    return SourceError("The downloaded DAISY package is incomplete or invalid.", reason=reason, retry="redownload")


def _storage(error: OSError) -> StorageError:
    reason = {13: "permission_denied", 28: "disk_full"}.get(error.errno or 0, "io_failure")
    return StorageError("The private book store could not be read or written.", reason=reason)


@dataclass(frozen=True, slots=True)
class DaisyReport:
    entries: int
    mp3_files: int
    smil_files: int
    smil_references: int
    title: str
    total_time: str


def _safe_name(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    parts = PurePosixPath(name).parts
    return ".." not in parts and not re.match(r"^[A-Za-z]:", name)


def _check_mp3_packet(data: bytes, size: int) -> None:
    header = int.from_bytes(data, "big")
    version, layer = (header >> 19) & 3, (header >> 17) & 3
    bitrate_index, rate_index = (header >> 12) & 15, (header >> 10) & 3
    if header >> 21 != 0x7FF or version == 1 or layer != 1 or not 1 <= bitrate_index <= 14 or rate_index == 3:
        raise ValueError("invalid MP3 frame")
    rates = (44100, 48000, 32000)
    bitrates = (
        (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
        if version == 3 else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
    )
    rate = rates[rate_index] // (1 if version == 3 else 2 if version == 2 else 4)
    expected_size = (144_000 if version == 3 else 72_000) * bitrates[bitrate_index] // rate + ((header >> 9) & 1)
    if size != expected_size:
        raise ValueError("incomplete MP3 frame")


def _declared_mp3_frames(media: BinaryIO) -> int | None:
    """Read the Xing/Info frame count, if present, without trusting its duration."""
    prefix = media.read(10)
    offset = 0
    if prefix.startswith(b"ID3") and len(prefix) == 10:
        offset = 10 + sum(byte << shift for byte, shift in zip(prefix[6:10], (21, 14, 7, 0), strict=True))
        if prefix[3] == 4 and prefix[5] & 0x10:
            offset += 10
    media.seek(offset)
    header = int.from_bytes(media.read(4), "big")
    version = (header >> 19) & 3
    mono = (header >> 6) & 3 == 3
    side_bytes = (17 if mono else 32) if version == 3 else (9 if mono else 17)
    crc_bytes = 0 if header & (1 << 16) else 2
    media.seek(offset + 4 + crc_bytes + side_bytes)
    index = media.read(12)
    if len(index) == 12 and index[:4] in {b"Xing", b"Info"} and int.from_bytes(index[4:8], "big") & 1:
        return int.from_bytes(index[8:12], "big")
    return None


def _audio_duration(archive: zipfile.ZipFile, info: zipfile.ZipInfo, storage_directory: Path) -> float:
    """Fully decode to a null sink, bounded in time, disk and captured output."""
    with tempfile.TemporaryDirectory(dir=storage_directory) as directory:
        path = Path(directory) / "audio.mp3"
        with archive.open(info) as source, path.open("wb") as destination:
            shutil.copyfileobj(source, destination, length=1024 * 1024)
        try:
            with tempfile.TemporaryFile(dir=directory) as probe, path.open("rb") as media:
                subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                     "stream=codec_name,duration,start_time,sample_rate:packet=pos,size",
                     "-of", "compact", str(path)],
                    check=True, stdout=probe, stderr=subprocess.DEVNULL,
                    timeout=_DECODE_TIMEOUT_SECONDS,
                )
                probe.seek(0)
                audio_metadata: dict[str, str] = {}
                declared_frames = _declared_mp3_frames(media)
                packets = 0
                for line in probe:
                    fields = line.decode().strip().split("|")
                    values = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
                    if fields[0] == "packet":
                        media.seek(int(values["pos"]))
                        _check_mp3_packet(media.read(4), int(values["size"]))
                        packets += 1
                    elif fields[0] == "stream":
                        audio_metadata = values
                if declared_frames is not None and packets != declared_frames:
                    raise ValueError("incomplete indexed MP3")
            if audio_metadata.get("codec_name") != "mp3":
                raise ValueError("not MP3")
            expected = float(audio_metadata.get("duration", ""))
            start = float(audio_metadata.get("start_time", "0"))
            sample_rate = float(audio_metadata.get("sample_rate", ""))
            with tempfile.TemporaryFile(dir=directory) as progress:
                subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                     "-i", str(path), "-map", "0:a:0", "-progress", "pipe:1",
                     "-stats_period", "3600", "-f", "null", "-"],
                    check=True, stdout=progress, stderr=subprocess.DEVNULL,
                    timeout=_DECODE_TIMEOUT_SECONDS,
                )
                progress.seek(0)
                duration = 0.0
                for line in progress:
                    if line.startswith(b"out_time_us="):
                        duration = int(line.partition(b"=")[2]) / 1_000_000
            # MP3 duration includes encoder delay and up to one padded frame.
            if duration <= 0 or abs(expected - start - duration) > 1152 / sample_rate + 0.002:
                raise ValueError("incomplete MP3")
            return duration
        except FileNotFoundError:
            raise SourceError("The local audio decoder is unavailable.", reason="decoder_unavailable") from None
        except subprocess.TimeoutExpired:
            raise SourceError("The complete local audio validation timed out.", reason="decoder_timeout") from None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, ZeroDivisionError):
            raise _invalid("invalid_audio") from None


def _resolve(base: str, reference: str) -> str:
    target = reference.split("#", 1)[0]
    return posixpath.normpath(posixpath.join(base, target)) if target else ""


def _read_text(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    if info.file_size > _MAX_MEMBER_BYTES:
        raise _invalid("oversized_navigation")
    return archive.read(info).decode("utf-8", errors="replace")


def _smil_root(text: str) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", text.strip()))
    except ElementTree.ParseError as error:
        raise _invalid("invalid_smil") from error


def smil_clock(value: str) -> Decimal:
    """Parse SMIL full/partial clocks and unit counts as exact source seconds."""
    value = value.strip().lower().removeprefix("npt=")
    try:
        if ":" in value:
            match = re.fullmatch(r"(?:(\d+):)?(\d{2}):(\d{2}(?:\.\d+)?)", value)
            if match is None:
                raise _invalid("invalid_clip")
            hours = Decimal(match[1] or "0")
            minutes, seconds = Decimal(match[2]), Decimal(match[3])
            if minutes >= 60 or seconds >= 60:
                raise _invalid("invalid_clip")
            result = hours * 3600 + minutes * 60 + seconds
        else:
            match = re.fullmatch(r"(\d+(?:\.\d+)?)(h|min|ms|s)?", value)
            if match is None:
                raise _invalid("invalid_clip")
            result = Decimal(match[1]) * {
                "h": Decimal(3600), "min": Decimal(60), "ms": Decimal("0.001"),
                "s": Decimal(1), None: Decimal(1),
            }[match[2]]
        if not result.is_finite() or result < 0:
            raise _invalid("invalid_clip")
        return result
    except InvalidOperation:
        raise _invalid("invalid_clip") from None


def validate_daisy_zip(path: Path) -> DaisyReport:
    """Check every member CRC, NCC→SMIL and SMIL→text/audio reference and MP3 member."""
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as error:
        raise _invalid("not_a_zip") from error
    except OSError as error:
        raise _storage(error) from error
    with archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        names = {info.filename: info for info in infos}
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if not _safe_name(info.filename) or stat.S_ISLNK(mode):
                raise _invalid("unsafe_entry")
        all_infos = archive.infolist()
        if len(all_infos) > _MAX_ARCHIVE_ENTRIES:
            raise _invalid("archive_budget")
        total_bytes = 0
        for info in all_infos:
            if info.file_size > _MAX_ARCHIVE_MEMBER_BYTES:
                raise _invalid("archive_budget")
            total_bytes += info.file_size
            if total_bytes > _MAX_ARCHIVE_BYTES:
                raise _invalid("archive_budget")
            if info.filename.lower().endswith((".html", ".htm", ".smil", ".xml")) and info.file_size > _MAX_MEMBER_BYTES:
                raise _invalid("oversized_navigation")
        try:
            if archive.testzip() is not None:
                raise _invalid("crc_mismatch")
        except zipfile.BadZipFile as error:
            raise _invalid("crc_mismatch") from error
        except OSError as error:
            raise _storage(error) from error
        ncc_info = next((i for i in infos if posixpath.basename(i.filename).lower() == "ncc.html"), None)
        if ncc_info is None:
            raise _invalid("missing_ncc")
        base = posixpath.dirname(ncc_info.filename)
        tree = HTMLParser(_read_text(archive, ncc_info))
        meta = {
            (node.attributes.get("name") or "").lower(): (node.attributes.get("content") or "").strip()
            for node in tree.css("meta")
        }
        pending: list[str] = []
        fragments: list[tuple[str, str, bool]] = []
        for link in tree.css("a[href]"):
            reference = link.attributes.get("href") or ""
            target = _resolve(base, reference)
            if target.lower().endswith(".smil"):
                pending.append(target)
                fragments.append((target, unquote(reference.partition("#")[2]), True))
        if not pending:
            raise _invalid("missing_navigation")
        pending.extend(n for n in names if n.lower().endswith(".smil"))
        seen: set[str] = set()
        references = 0
        audio: set[str] = set()
        clips: list[tuple[str, ElementTree.Element]] = []
        roots: dict[str, ElementTree.Element] = {}
        while pending:
            smil_name = pending.pop()
            if smil_name in seen:
                continue
            info = names.get(smil_name)
            if info is None:
                raise _invalid("missing_reference")
            seen.add(smil_name)
            root = _smil_root(_read_text(archive, info))
            roots[smil_name] = root
            for element in root.iter():
                source = element.get("src")
                if not source:
                    continue
                references += 1
                target = _resolve(posixpath.dirname(smil_name), source)
                if element.tag.rsplit("}", 1)[-1] == "audio":
                    clips.append((target, element))
                if target not in names:
                    raise _invalid("missing_reference")
                if "#" in source:
                    fragments.append((target, unquote(source.partition("#")[2]), False))
                if target.lower().endswith(".smil"):
                    pending.append(target)
                elif target.lower().endswith(".mp3"):
                    audio.add(target)
        text_ids = {ncc_info.filename: {node.attributes.get("id") for node in tree.css("[id]")}}
        # NCC links can identify a par directly or its synchronized text child,
        # never an arbitrary element such as an individual audio clip.
        navigation_ids: dict[str, set[str | None]] = {}
        for target, fragment, navigation in fragments:
            if not fragment:
                if navigation:
                    raise _invalid("missing_reference")
                continue
            if target in roots and navigation:
                if target not in navigation_ids:
                    ids: set[str | None] = set()
                    for par in roots[target].iter():
                        if par.tag.rsplit("}", 1)[-1] == "par":
                            ids.add(par.get("id"))
                            ids.update(child.get("id") for child in par
                                       if child.tag.rsplit("}", 1)[-1] == "text" and child.get("src"))
                    navigation_ids[target] = ids
                found = fragment in navigation_ids[target]
            elif target in roots:
                found = any(element.get("id") == fragment for element in roots[target].iter())
            else:
                if target not in text_ids:
                    document = HTMLParser(_read_text(archive, names[target]))
                    text_ids[target] = {node.attributes.get("id") for node in document.css("[id]")}
                found = fragment in text_ids[target]
            if not found:
                raise _invalid("missing_reference")
        smil_members = [n for n in names if n.lower().endswith(".smil")]
        mp3_members = [n for n in names if n.lower().endswith(".mp3")]
        if not mp3_members or not audio:
            raise _invalid("no_audio")
        durations = {name: _audio_duration(archive, names[name], path.parent) for name in mp3_members}
        for target, element in clips:
            if target not in durations:
                raise _invalid("invalid_audio")
            begin = float(smil_clock(element.get("clip-begin") or element.get("clipBegin") or "0"))
            end_value = element.get("clip-end") or element.get("clipEnd")
            end = float(smil_clock(end_value)) if end_value is not None else durations[target]
            if not 0 <= begin < end <= durations[target] + 0.001:
                raise _invalid("invalid_clip")
        return DaisyReport(
            entries=len(infos),
            mp3_files=len(mp3_members),
            smil_files=len(smil_members),
            smil_references=references,
            title=meta.get("dc:title", ""),
            total_time=meta.get("ncc:totaltime", ""),
        )


def ensure_private_directory(directory: Path) -> None:
    try:
        info = directory.lstat()
    except OSError as error:
        raise _storage(error) from error
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid():
        raise StorageError("The book directory must be a private directory owned by this user.", reason="unsafe_directory")


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def publish_daisy(staging: Path, directory: Path, website_id: str) -> DaisyArtifact:
    """Validate `staging` (inside `directory`) and publish it read-only; staging never survives."""
    try:
        ensure_private_directory(directory)
        if not re.fullmatch(r"[a-z]?[0-9]{3,12}", website_id):
            raise StorageError("The book identity cannot name a local file.", reason="invalid_identity")
        try:
            report = validate_daisy_zip(staging)
            digest = _digest(staging)
            with staging.open("rb") as stream:
                os.fsync(stream.fileno())
            staging.chmod(0o400)
            final = directory / f"{website_id}-{digest[:16]}.zip"
            if final.exists():
                if _digest(final) != digest:
                    raise StorageError("A different local copy already uses this name.", reason="conflict")
            else:
                os.link(staging, final)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return DaisyArtifact(
                path=final,
                size=final.stat().st_size,
                sha256=digest,
                entries=report.entries,
                mp3_files=report.mp3_files,
                smil_files=report.smil_files,
                smil_references=report.smil_references,
                title=report.title,
                total_time=report.total_time,
            )
        except OSError as error:
            raise _storage(error) from error
    finally:
        staging.unlink(missing_ok=True)
