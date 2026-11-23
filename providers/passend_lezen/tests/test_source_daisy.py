"""Complete-package validation and atomic publication of personal DAISY ZIPs (synthetic packages)."""

from __future__ import annotations

import stat
import struct
import zipfile
from pathlib import Path

import pytest

from providers.passend_lezen.module.source_daisy import publish_daisy, validate_daisy_zip
from providers.passend_lezen.module.source_models import SourceError, StorageError
from providers.passend_lezen.tests.source_test_audio import tiny_mp3

MP3 = tiny_mp3()
NCC = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head>
<meta name="dc:title" content="Synthetisch boek" />
<meta name="dc:format" content="Daisy 2.02" />
<meta name="ncc:multimediaType" content="audioNcc" />
<meta name="ncc:totalTime" content="00:00:00.200" />
</head><body>
<h1 id="h1"><a href="part1.smil#t1">Hoofdstuk 1</a></h1>
<span class="page-normal" id="p1"><a href="part1.smil#t2">1</a></span>
<h1 id="h2"><a href="part2.smil#t3">Hoofdstuk 2</a></h1>
</body></html>"""


def smil(audio: str, par: str) -> str:
    return (
        '<?xml version="1.0"?><!DOCTYPE smil PUBLIC "-//W3C//DTD SMIL 1.0//EN" "x"><smil><body><seq>'
        f'<par id="{par}"><text src="ncc.html#h1"/><seq><audio src="{audio}" clip-begin="npt=0.000s" clip-end="npt=0.100s" id="a{par}"/></seq></par>'
        "</seq></body></smil>"
    )


def package(path: Path, *, prefix: str = "", omit: tuple[str, ...] = (), extra: dict[str, bytes] | None = None) -> Path:
    files: dict[str, bytes] = {
        "ncc.html": NCC.encode(),
        "part1.smil": (smil("part1.mp3", "t1").replace("</seq></body>", '<par id="t2"><text src="ncc.html#p1"/></par></seq></body>')).encode(),
        "part2.smil": smil("part2.mp3", "t3").encode(),
        "master.smil": b'<?xml version="1.0"?><smil><body><ref src="part1.smil"/><ref src="part2.smil"/></body></smil>',
        "part1.mp3": MP3,
        "part2.mp3": MP3,
    }
    files.update(extra or {})
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in files.items():
            if name not in omit:
                archive.writestr(zipfile.ZipInfo(prefix + name, date_time=(2020, 1, 1, 0, 0, 0)), data)
    return path


def test_valid_package_reports_counts(tmp_path: Path) -> None:
    report = validate_daisy_zip(package(tmp_path / "book.zip"))
    assert (report.entries, report.mp3_files, report.smil_files) == (6, 2, 3)
    assert report.smil_references == 7
    assert (report.title, report.total_time) == ("Synthetisch boek", "00:00:00.200")


def test_package_inside_a_directory_resolves_relative_references(tmp_path: Path) -> None:
    report = validate_daisy_zip(package(tmp_path / "book.zip", prefix="Boek/"))
    assert report.mp3_files == 2


def corrupt(path: Path, member: str) -> None:
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(member)
    data = bytearray(path.read_bytes())
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start + 20] ^= 0xFF
    path.write_bytes(bytes(data))


def test_corrupt_crc_fails_validation(tmp_path: Path) -> None:
    path = package(tmp_path / "book.zip")
    corrupt(path, "part2.mp3")
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(path)
    assert error.value.reason == "crc_mismatch"


@pytest.mark.parametrize("missing", ["part2.smil", "part1.mp3"])
def test_missing_navigation_or_audio_reference_fails(tmp_path: Path, missing: str) -> None:
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", omit=(missing,)))
    assert error.value.reason == "missing_reference"


def test_package_without_ncc_fails(tmp_path: Path) -> None:
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", omit=("ncc.html",)))
    assert error.value.reason == "missing_ncc"


def test_package_without_mp3_audio_fails(tmp_path: Path) -> None:
    path = tmp_path / "book.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ncc.html", NCC.replace("part1.smil#t1", "x.smil#t1").replace('<h1 id="h2"><a href="part2.smil#t3">Hoofdstuk 2</a></h1>', "").replace('<span class="page-normal" id="p1"><a href="part1.smil#t2">1</a></span>', ""))
        archive.writestr("x.smil", '<smil><body><par id="t1"><text src="ncc.html#h1"/></par></body></smil>')
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(path)
    assert error.value.reason == "no_audio"


def test_fake_mp3_payload_fails(tmp_path: Path) -> None:
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", extra={"part2.mp3": b"<html>expired</html>"}))
    assert error.value.reason == "invalid_audio"


@pytest.mark.parametrize(
    "payload",
    [b"ID3\x04\x00\x00\x00\x00\x00\x00", MP3[: len(MP3) // 2], MP3[:-1], MP3[:-100], MP3[:-288]],
    ids=["header-only", "half-file", "last-byte", "last-frame", "whole-frame"],
)
def test_crc_valid_but_incomplete_mp3_is_rejected(tmp_path: Path, payload: bytes) -> None:
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", extra={"part2.mp3": payload}))
    assert error.value.reason == "invalid_audio"


@pytest.mark.parametrize(
    ("begin", "end"),
    [("0.2", "0.1"), ("-0.1", "0.1"), ("0", "5"), ("0", "nan"), ("oops", "0.1")],
)
def test_impossible_smil_clip_bounds_are_rejected(tmp_path: Path, begin: str, end: str) -> None:
    navigation = smil("part2.mp3", "t3").replace("npt=0.000s", f"npt={begin}s").replace("npt=0.100s", f"npt={end}s")
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", extra={"part2.smil": navigation.encode()}))
    assert error.value.reason == "invalid_clip"


@pytest.mark.parametrize(
    ("member", "old", "new"),
    [
        ("ncc.html", "part1.smil#t1", "part1.smil#missing"),
        ("ncc.html", "part1.smil#t1", "part1.smil#at1"),
        ("part2.smil", "ncc.html#h1", "ncc.html#missing"),
    ],
)
def test_existing_paths_with_invalid_navigation_fragments_are_rejected(
    tmp_path: Path, member: str, old: str, new: str,
) -> None:
    text = NCC if member == "ncc.html" else smil("part2.mp3", "t3")
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", extra={member: text.replace(old, new).encode()}))
    assert error.value.reason == "missing_reference"


@pytest.mark.parametrize("budget", ["entry_count", "member_bytes", "total_bytes", "compressed_navigation"])
def test_zip_budgets_are_checked_before_any_crc_inflation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: str,
) -> None:
    path = tmp_path / "bomb.zip"
    count = 20_001 if budget == "entry_count" else 17 if budget == "total_bytes" else 1
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for index in range(count):
            info = zipfile.ZipInfo(f"{index}.bin", date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            if budget == "compressed_navigation":
                info.filename = "ncc.html"
                archive.writestr(info, b"x" * (8 * 1024 * 1024 + 1))
            else:
                archive.writestr(info, b"x")
    if budget in {"member_bytes", "total_bytes"}:
        data = bytearray(path.read_bytes())
        offset = data.index(b"PK\x01\x02")
        for _ in range(count):
            length, extra, comment = struct.unpack_from("<HHH", data, offset + 28)
            size = 512 * 1024 * 1024 + (budget == "member_bytes")
            struct.pack_into("<I", data, offset + 24, size)
            offset += 46 + length + extra + comment
        path.write_bytes(data)

    def forbidden_inflation(_archive: zipfile.ZipFile) -> str | None:
        pytest.fail("CRC decompression started before ZIP budgets were checked")

    monkeypatch.setattr(zipfile.ZipFile, "testzip", forbidden_inflation)
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(path)
    expected = "oversized_navigation" if budget == "compressed_navigation" else "archive_budget"
    assert error.value.reason == expected

@pytest.mark.parametrize("name", ["../escape.txt", "/abs.txt", "dir/../../x"])
def test_unsafe_member_paths_fail(tmp_path: Path, name: str) -> None:
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(package(tmp_path / "book.zip", extra={name: b"x"}))
    assert error.value.reason == "unsafe_entry"


def test_non_zip_fails(tmp_path: Path) -> None:
    path = tmp_path / "book.zip"
    path.write_bytes(b"<html>Bezig met voorbereiden</html>")
    with pytest.raises(SourceError) as error:
        validate_daisy_zip(path)
    assert error.value.reason == "not_a_zip"


def private_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "books"
    directory.mkdir(mode=0o700)
    return directory


def test_publish_removes_staging_and_sets_content_addressed_read_only_artifact(tmp_path: Path) -> None:
    directory = private_dir(tmp_path)
    staging = package(directory / ".staging-1.zip")
    artifact = publish_daisy(staging, directory, "a900001")
    assert not staging.exists()
    assert artifact.path.parent == directory and artifact.path.name.startswith("a900001-")
    assert stat.S_IMODE(artifact.path.stat().st_mode) == 0o400
    assert artifact.size == artifact.path.stat().st_size and len(artifact.sha256) == 64
    assert [p.name for p in directory.iterdir()] == [artifact.path.name]


def test_publish_of_identical_package_reuses_existing_artifact(tmp_path: Path) -> None:
    directory = private_dir(tmp_path)
    first = publish_daisy(package(directory / ".staging-1.zip"), directory, "a900001")
    second = publish_daisy(package(directory / ".staging-2.zip"), directory, "a900001")
    assert first.path == second.path and len(list(directory.iterdir())) == 1


def test_invalid_package_is_never_published_and_staging_is_removed(tmp_path: Path) -> None:
    directory = private_dir(tmp_path)
    staging = package(directory / ".staging-1.zip", omit=("part1.mp3",))
    with pytest.raises(SourceError):
        publish_daisy(staging, directory, "a900001")
    assert list(directory.iterdir()) == []


def test_publish_refuses_non_private_or_symlinked_directory(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    with pytest.raises(StorageError):
        publish_daisy(package(shared / ".staging.zip"), shared, "a900001")
    real = private_dir(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(StorageError):
        publish_daisy(package(real / ".staging.zip"), link, "a900001")
