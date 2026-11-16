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
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from selectolax.parser import HTMLParser

from .source_models import DaisyArtifact, SourceError, StorageError

_MAX_MEMBER_BYTES = 8 * 1024 * 1024  # NCC/SMIL text members; audio is only sniffed.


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


def _is_mp3(head: bytes) -> bool:
    return head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)


def _resolve(base: str, reference: str) -> str:
    target = reference.split("#", 1)[0]
    return posixpath.normpath(posixpath.join(base, target)) if target else ""


def _read_text(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    if info.file_size > _MAX_MEMBER_BYTES:
        raise _invalid("oversized_navigation")
    return archive.read(info).decode("utf-8", errors="replace")


def _smil_sources(text: str) -> list[str]:
    try:
        root = ElementTree.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", text.strip()))
    except ElementTree.ParseError as error:
        raise _invalid("invalid_smil") from error
    return [element.get("src") or "" for element in root.iter() if element.get("src")]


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
        for link in tree.css("a[href]"):
            target = _resolve(base, link.attributes.get("href") or "")
            if target.lower().endswith(".smil"):
                pending.append(target)
        if not pending:
            raise _invalid("missing_navigation")
        pending.extend(n for n in names if n.lower().endswith(".smil"))
        seen: set[str] = set()
        references = 0
        audio: set[str] = set()
        while pending:
            smil_name = pending.pop()
            if smil_name in seen:
                continue
            info = names.get(smil_name)
            if info is None:
                raise _invalid("missing_reference")
            seen.add(smil_name)
            for source in _smil_sources(_read_text(archive, info)):
                references += 1
                target = _resolve(posixpath.dirname(smil_name), source)
                if target not in names:
                    raise _invalid("missing_reference")
                if target.lower().endswith(".smil"):
                    pending.append(target)
                elif target.lower().endswith(".mp3"):
                    audio.add(target)
        smil_members = [n for n in names if n.lower().endswith(".smil")]
        mp3_members = [n for n in names if n.lower().endswith(".mp3")]
        if not mp3_members or not audio:
            raise _invalid("no_audio")
        for name in mp3_members:
            with archive.open(names[name]) as member:
                if not _is_mp3(member.read(4)):
                    raise _invalid("invalid_audio")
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
