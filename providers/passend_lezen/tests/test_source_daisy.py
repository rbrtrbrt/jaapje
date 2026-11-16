"""Complete-package validation and atomic publication of personal DAISY ZIPs (synthetic packages)."""

from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest

from providers.passend_lezen.module.source_daisy import publish_daisy, validate_daisy_zip
from providers.passend_lezen.module.source_models import SourceError, StorageError

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x00" * 64
NCC = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head>
<meta name="dc:title" content="Synthetisch boek" />
<meta name="dc:format" content="Daisy 2.02" />
<meta name="ncc:multimediaType" content="audioNcc" />
<meta name="ncc:totalTime" content="00:01:40" />
</head><body>
<h1 id="h1"><a href="part1.smil#t1">Hoofdstuk 1</a></h1>
<span class="page-normal" id="p1"><a href="part1.smil#t2">1</a></span>
<h1 id="h2"><a href="part2.smil#t3">Hoofdstuk 2</a></h1>
</body></html>"""


def smil(audio: str, par: str) -> str:
    return (
        '<?xml version="1.0"?><!DOCTYPE smil PUBLIC "-//W3C//DTD SMIL 1.0//EN" "x"><smil><body><seq>'
        f'<par id="{par}"><text src="ncc.html#h1"/><seq><audio src="{audio}" clip-begin="npt=0.000s" clip-end="npt=5.000s" id="a{par}"/></seq></par>'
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
                archive.writestr(prefix + name, data)
    return path


def test_valid_package_reports_counts(tmp_path: Path) -> None:
    report = validate_daisy_zip(package(tmp_path / "book.zip"))
    assert (report.entries, report.mp3_files, report.smil_files) == (6, 2, 3)
    assert report.smil_references == 7
    assert (report.title, report.total_time) == ("Synthetisch boek", "00:01:40")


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


def test_publish_moves_validated_package_atomically_and_read_only(tmp_path: Path) -> None:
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
