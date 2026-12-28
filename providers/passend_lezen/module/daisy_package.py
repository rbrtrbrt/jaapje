"""Prepare complete private DAISY audio without publication or audio output.

The unchanged personal ZIP retains all watermark and source restrictions. Schema-1
``daisy-playback.json`` records ordered clip/source-time intervals and real NCC
navigation. No entitlement is inferred here; the source adapter owns access checks.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import stat
import subprocess
import zipfile
import zlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from selectolax.parser import HTMLParser

from .contracts import PLError
from .ports import BookPackage, NodeAnchor
from .source_daisy import smil_clock, validate_daisy_zip
from .source_models import DaisyArtifact, PassendLezenError

_MANIFEST = "daisy-playback.json"
_MAX_MEMBERS = 100_000
_MAX_MEMBER = 2 * 1024**3
_MAX_TOTAL = 64 * 1024**3
_MAX_TEXT = 8 * 1024**2
_CHUNK = 1024**2


def _invalid() -> PLError:
    return PLError("source_error", "Het volledige luisterboek is ongeldig of niet ondersteund.", reason="invalid_artifact")


def _storage(error: OSError | None = None) -> PLError:
    reason = {13: "permission_denied", 28: "disk_full"}.get((error.errno or 0) if error else 0, "unsafe_staging" if error is None else "io_failure")
    return PLError("storage_error", "Het luisterboek kon niet veilig worden opgeslagen.", reason=reason)


def _reference(base: str, value: str) -> tuple[str, str]:
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.query or "\\" in value or "\x00" in value:
        raise _invalid()
    target = unquote(parsed.path)
    if target.startswith("/") or "\\" in target or "\x00" in target:
        raise _invalid()
    name = posixpath.normpath(posixpath.join(posixpath.dirname(base), target)) if target else base
    if name == ".." or name.startswith("../"):
        raise _invalid()
    return name, unquote(parsed.fragment)


def _inventory(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if not infos or len(infos) > _MAX_MEMBERS:
        raise _invalid()
    names: dict[str, zipfile.ZipInfo] = {}
    folded: dict[str, str] = {}
    total = 0
    for info in infos:
        name = info.filename.rstrip("/") if info.is_dir() else info.filename
        parts = name.split("/")
        mode = info.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if (not name or info.orig_filename != info.filename or any(p in {"", ".", ".."} for p in parts)
                or "\\" in name or ":" in name or any(ord(c) < 32 for c in name)
                or kind not in {0, stat.S_IFREG, stat.S_IFDIR}
                or info.flag_bits & 1 or name.casefold() in folded
                or info.file_size > _MAX_MEMBER or info.file_size < 0):
            raise _invalid()
        if (info.is_dir() and kind == stat.S_IFREG) or (not info.is_dir() and kind == stat.S_IFDIR):
            raise _invalid()
        total += info.file_size
        if total > _MAX_TOTAL:
            raise _invalid()
        folded[name.casefold()] = name
        names[name] = info
    for name in names:
        parent = posixpath.dirname(name)
        while parent:
            collision = folded.get(parent.casefold())
            if collision is not None and not names[collision].is_dir():
                raise _invalid()
            parent = posixpath.dirname(parent)
    return {name: info for name, info in names.items() if not info.is_dir()}


def _text(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    if info.file_size > _MAX_TEXT:
        raise _invalid()
    data = archive.read(info)
    if b"<!ENTITY" in data.upper():
        raise _invalid()
    return data.decode("utf-8-sig")


def _duration(path: Path) -> Decimal:
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries", "stream=codec_name:format=duration", "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=30,
        )
        if probe.returncode != 0:
            raise _invalid()
        data = json.loads(probe.stdout)
        if not data.get("streams") or any(stream.get("codec_name") != "mp3" for stream in data["streams"]):
            raise _invalid()
        duration = Decimal(str(data["format"]["duration"]))
        if not duration.is_finite() or duration <= 0:
            raise _invalid()
        decoded = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode", "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:a", "-f", "null", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, timeout=max(30, float(duration) * 2 + 10),
        )
        if decoded.returncode != 0:
            raise _invalid()
        return duration
    except FileNotFoundError:
        raise PLError("source_error", "De lokale audiodecoder is niet beschikbaar.", reason="decoder_unavailable") from None
    except subprocess.TimeoutExpired:
        raise PLError("source_error", "De audiocontrole duurde te lang.", reason="decoder_timeout") from None
    except (ValueError, KeyError, TypeError, InvalidOperation):
        raise _invalid() from None


@dataclass(frozen=True, slots=True)
class _Navigation:
    target: str
    fragment: str
    label: str
    level: int
    kind: Literal["part", "chapter", "page", "section"]


def _navigation(text: str, ncc: str, names: dict[str, zipfile.ZipInfo]) -> list[_Navigation]:
    tree = HTMLParser(text)
    result: list[_Navigation] = []
    for link in tree.css("a[href]"):
        parent = link.parent
        while parent is not None:
            classes = (parent.attributes.get("class") or "").lower().split()
            if parent.tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or (
                parent.tag == "span" and any(c.startswith("page-") for c in classes)
            ):
                break
            parent = parent.parent
        if parent is None:
            continue
        classes = (parent.attributes.get("class") or "").lower().split()
        is_page = any(c.startswith("page-") for c in classes)
        target, fragment = _reference(ncc, link.attributes.get("href") or "")
        if target not in names or not target.lower().endswith(".smil"):
            raise _invalid()
        label = link.text(separator=" ", strip=True)
        if not label:
            raise _invalid()
        level = int(parent.tag[1]) if parent.tag.startswith("h") else 7
        kind = "page" if is_page else "part" if "part" in classes else "chapter" if level == 1 else "section"
        result.append(_Navigation(target, fragment, label, level, kind))
    if not result:
        raise _invalid()
    return result


def _timeline(archive: zipfile.ZipFile, names: dict[str, zipfile.ZipInfo], navigation: list[_Navigation], audio: dict[str, tuple[str, Decimal]]) -> tuple[list[dict[str, str | float]], dict[tuple[str, str], Decimal], Decimal]:
    clips: list[dict[str, str | float]] = []
    anchors: dict[tuple[str, str], Decimal] = {}
    elapsed = Decimal(0)
    ordered = list(dict.fromkeys(node.target for node in navigation))
    extra = {name for name in names if name.lower().endswith(".smil")} - set(ordered)
    if extra:
        # DAISY 2.02 master.smil is an index, not another track. It must
        # confirm the complete NCC order, not add or hide playable content.
        if len(extra) != 1:
            raise _invalid()
        master = extra.pop()
        if posixpath.basename(master).lower() != "master.smil":
            raise _invalid()
        index = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", _text(archive, names[master])))
        refs: list[str] = []
        for element in index.iter():
            tag = element.tag.rsplit("}", 1)[-1].lower()
            if tag == "ref":
                target, fragment = _reference(master, element.get("src") or "")
                if fragment:
                    raise _invalid()
                refs.append(target)
            elif tag not in {"smil", "head", "meta", "metadata", "layout", "region", "body", "seq"}:
                raise _invalid()
        if refs != ordered:
            raise _invalid()
    for name in ordered:
        root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", _text(archive, names[name])))
        anchors[name, ""] = elapsed
        count = 0

        def visit(element: ET.Element, depth: int = 0, name: str = name) -> None:
            nonlocal elapsed, count
            count += 1
            if depth > 128 or count > _MAX_MEMBERS:
                raise _invalid()
            tag = element.tag.rsplit("}", 1)[-1].lower()
            if any(key.lower() in {"repeat", "repeatcount", "repeatdur", "speed", "begin", "end"} for key in element.attrib):
                raise _invalid()
            identifier = element.get("id")
            if identifier:
                if (name, identifier) in anchors:
                    raise _invalid()
                anchors[name, identifier] = elapsed
            if tag == "audio":
                target, fragment = _reference(name, element.get("src") or "")
                if target not in audio or fragment:
                    raise _invalid()
                file, duration = audio[target]
                begin = smil_clock(element.get("clip-begin") or element.get("clipBegin") or "0")
                end_value = element.get("clip-end") or element.get("clipEnd")
                end = smil_clock(end_value) if end_value else duration
                if begin >= end or end > duration:
                    raise _invalid()
                finish = elapsed + end - begin
                clips.append({"file": file, "clip_begin": float(begin), "clip_end": float(end), "source_start": float(elapsed), "source_end": float(finish)})
                elapsed = finish
            elif tag == "par":
                # One audio branch may be a sequence of clips. Parallel audio
                # branches cannot be concatenated without changing source time.
                branch = None
                for child in element:
                    kind = child.tag.rsplit("}", 1)[-1].lower()
                    if kind == "text":
                        visit(child, depth + 1)
                    elif kind in {"audio", "seq"} and branch is None:
                        branch = child
                    else:
                        raise _invalid()
                if branch is None:
                    raise _invalid()
                start = elapsed
                visit(branch, depth + 1)
                if elapsed == start:
                    raise _invalid()
            elif tag in {"smil", "body", "seq"}:
                for child in element:
                    visit(child, depth + 1)
            elif tag not in {"head", "meta", "metadata", "layout", "region", "text"}:
                raise _invalid()

        visit(root)
    if not clips or not math.isfinite(float(elapsed)):
        raise _invalid()
    return clips, anchors, elapsed


def prepare_daisy(artifact: DaisyArtifact, staging: Path) -> BookPackage:
    """Validate every original ZIP member and every MP3, then return staged files.

    Staging must already be private. All newly created files are removed on failure;
    neither the original ZIP nor any caller-owned entry is changed or published.
    """
    created: list[Path] = []
    complete = False
    try:
        info = staging.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise _storage()
        source_info = artifact.path.lstat()
        if not stat.S_ISREG(source_info.st_mode) or source_info.st_size != artifact.size:
            raise _invalid()
        with artifact.path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != artifact.sha256:
                raise _invalid()
        with zipfile.ZipFile(artifact.path) as archive:
            names = _inventory(archive)  # Bounds and collision checks precede CRC/decompression.
            validate_daisy_zip(artifact.path)
            nccs = [name for name in names if posixpath.basename(name).lower() == "ncc.html"]
            if len(nccs) != 1:
                raise _invalid()
            navigation = _navigation(_text(archive, names[nccs[0]]), nccs[0], names)
            audio: dict[str, tuple[str, Decimal]] = {}
            for index, name in enumerate(sorted(name for name in names if name.lower().endswith(".mp3")), 1):
                file = f"audio-{index:06d}.mp3"
                path = staging / file
                with path.open("xb") as output:
                    created.append(path)
                    os.fchmod(output.fileno(), 0o600)
                    with archive.open(names[name]) as source:
                        while chunk := source.read(_CHUNK):
                            output.write(chunk)
                audio[name] = file, _duration(path)
                path.chmod(0o400)
            clips, anchors, duration = _timeline(archive, names, navigation, audio)
        nodes: list[NodeAnchor] = []
        hierarchy: list[tuple[int, str]] = []
        previous = Decimal(-1)
        for index, node in enumerate(navigation):
            start = anchors.get((node.target, node.fragment))
            if start is None or start < previous:
                raise _invalid()
            previous = start
            while hierarchy and hierarchy[-1][0] >= node.level:
                hierarchy.pop()
            path = tuple(label for _, label in hierarchy) + (node.label,)
            if node.kind != "page":
                hierarchy.append((node.level, node.label))
            key = "daisy_" + hashlib.sha256(f"{artifact.sha256}:{index}:{node.target}#{node.fragment}".encode()).hexdigest()[:32]
            nodes.append(NodeAnchor(key, node.label, node.kind, path, float(start)))
        archive_name = artifact.path.name
        if archive_name in {_MANIFEST, *(item[0] for item in audio.values())} or not archive_name.lower().endswith(".zip"):
            raise _invalid()
        destination = staging / archive_name
        if artifact.path.absolute() != destination.absolute():
            with destination.open("xb") as output:
                created.append(destination)
                os.fchmod(output.fileno(), 0o600)
                with artifact.path.open("rb") as source:
                    while chunk := source.read(_CHUNK):
                        output.write(chunk)
            with destination.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != artifact.sha256:
                    raise _invalid()
            destination.chmod(0o400)
        manifest = {"schema": 1, "archive": archive_name, "source_version": artifact.sha256,
                    "duration_seconds": float(duration), "clips": clips,
                    "nodes": [{"node_key": node.node_key, "label": node.label, "kind": node.kind, "path": list(node.path), "start_seconds": node.start_seconds} for node in nodes]}
        with (staging / _MANIFEST).open("x", encoding="utf-8") as output:
            created.append(staging / _MANIFEST)
            os.fchmod(output.fileno(), 0o600)
            json.dump(manifest, output, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            output.write("\n")
        (staging / _MANIFEST).chmod(0o400)
        complete = True
        return BookPackage(artifact.sha256, float(duration), tuple(nodes), (archive_name, _MANIFEST, *(item[0] for item in audio.values())))
    except PLError:
        raise
    except OSError as error:
        raise _storage(error) from None
    except PassendLezenError as error:
        if error.reason in {"decoder_unavailable", "decoder_timeout"}:
            message = "De lokale audiodecoder is niet beschikbaar." if error.reason == "decoder_unavailable" else "De audiocontrole duurde te lang."
            raise PLError("source_error", message, reason=error.reason) from None
        raise _invalid() from None
    except (zipfile.BadZipFile, zlib.error, EOFError, ET.ParseError, UnicodeError, ValueError, RuntimeError, NotImplementedError):
        raise _invalid() from None
    finally:
        if not complete:
            for path in reversed(created):
                path.unlink(missing_ok=True)
