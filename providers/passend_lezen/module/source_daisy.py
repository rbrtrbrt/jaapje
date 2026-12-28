"""Structural checks on personal DAISY 2.02 downloads and strict per-file audio verification."""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import unquote
from xml.etree import ElementTree

from selectolax.parser import HTMLParser

from .source_models import SourceError, StorageError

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


def _run_decoder(args: list[str], output: BinaryIO, cancel: threading.Event | None) -> None:
    deadline = time.monotonic() + _DECODE_TIMEOUT_SECONDS
    with subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL
    ) as process:
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    raise _invalid("cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, _DECODE_TIMEOUT_SECONDS)
                try:
                    code = process.wait(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    continue
                if code:
                    raise _invalid("invalid_audio")
                return
        finally:
            if process.returncode is None:
                process.kill()


def validate_mp3(path: Path, *, cancel: threading.Event | None = None) -> float:
    """Verify packet boundaries, index and complete decode once, outside the audio loop."""
    try:
        # Keep unnamed probe output on the private SSD.
        with tempfile.TemporaryFile(dir=path.parent) as probe, path.open("rb") as media:
            _run_decoder(
                ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
                 "stream=codec_name,duration,start_time,sample_rate:packet=pos,size",
                 "-of", "compact", str(path)], probe, cancel,
            )
            probe.seek(0)
            audio_metadata: dict[str, str] = {}
            declared_frames = _declared_mp3_frames(media)
            packets = 0
            for line in probe:
                fields = line.decode().strip().split("|")
                values = dict(field.split("=", 1) for field in fields[1:] if "=" in field)
                if fields[0] == "packet":
                    if cancel is not None and cancel.is_set():
                        raise _invalid("cancelled")
                    media.seek(int(values["pos"]))
                    _check_mp3_packet(media.read(4), int(values["size"]))
                    packets += 1
                elif fields[0] == "stream":
                    if audio_metadata or values.get("codec_name") != "mp3":
                        raise _invalid("invalid_audio")
                    audio_metadata = values
            if not packets or (declared_frames is not None and packets != declared_frames):
                raise _invalid("invalid_audio")
        expected = float(audio_metadata["duration"])
        start = float(audio_metadata.get("start_time", "0"))
        sample_rate = float(audio_metadata["sample_rate"])
        with tempfile.TemporaryFile(dir=path.parent) as progress:
            _run_decoder(
                ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                 "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:a:0",
                 "-progress", "pipe:1", "-stats_period", "3600", "-f", "null", "-"],
                progress, cancel,
            )
            progress.seek(0)
            duration = 0.0
            for line in progress:
                if line.startswith(b"out_time_us="):
                    duration = int(line.partition(b"=")[2]) / 1_000_000
        # MP3 duration includes encoder delay and up to one padded frame.
        if duration <= 0 or abs(expected - start - duration) > 1152 / sample_rate + 0.002:
            raise _invalid("invalid_audio")
        return duration
    except FileNotFoundError:
        raise SourceError("The local audio decoder is unavailable.", reason="decoder_unavailable") from None
    except subprocess.TimeoutExpired:
        raise SourceError("The complete local audio validation timed out.", reason="decoder_timeout") from None
    except (OSError, KeyError, ValueError, TypeError, ZeroDivisionError):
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


def validate_daisy_zip(
    path: Path, *, extract_member: Callable[[zipfile.ZipFile, zipfile.ZipInfo], None] | None = None
) -> DaisyReport:
    """Check structure and CRCs. An extractor consumes each member to EOF for later gated decode."""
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
            for info in infos:
                if extract_member is not None and info.file_size:
                    extract_member(archive, info)
                else:
                    with archive.open(info) as member:
                        while member.read(1024 * 1024):
                            pass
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
        if extract_member is None:
            # Standalone archive inspection has no playback job to finish the checks.
            durations: dict[str, float] = {}
            with tempfile.TemporaryDirectory(dir=path.parent) as directory:
                media = Path(directory) / "audio.mp3"
                for name in mp3_members:
                    with archive.open(names[name]) as source, media.open("wb") as destination:
                        shutil.copyfileobj(source, destination, length=1024 * 1024)
                    durations[name] = validate_mp3(media)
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
