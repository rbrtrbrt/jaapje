"""Complete DAISY preparation through the public filesystem seam; no audio output."""

import hashlib
import json
import stat
import subprocess
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from providers.passend_lezen.module.contracts import PLError
from providers.passend_lezen.module.source_models import DaisyArtifact


@pytest.fixture
def mp3(tmp_path: Path) -> bytes:
    path = tmp_path / "fixture.mp3"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         "sine=frequency=440:sample_rate=22050:duration=1", "-map_metadata", "-1",
         "-codec:a", "libmp3lame", "-b:a", "32k", str(path)],
        check=True, timeout=15, capture_output=True,
    )
    return path.read_bytes()


def package(tmp_path: Path, audio: bytes, *, extra: tuple[str, bytes] | None = None) -> DaisyArtifact:
    path = tmp_path / "personal.zip"
    ncc = '<html><head><meta name="dc:title" content="Test"/></head><body><h1><a href="one.smil#a">Hoofdstuk</a></h1><h2><a href="one.smil#b">Onderdeel</a></h2><h1><a href="two.smil#c">Slot</a></h1></body></html>'
    one = '<smil><body><seq><par id="a"><audio src="audio/voice.mp3" clip-begin="npt=0.1s" clip-end="npt=0.4s"/></par><par id="b"><audio src="audio/voice.mp3" clip-begin="400ms" clip-end="00:00:00.700"/></par></seq></body></smil>'
    two = '<smil><body><seq><par id="c"><audio src="audio/voice.mp3" clip-begin="0.2s" clip-end="0.4s"/></par></seq></body></smil>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("book/ncc.html", ncc)
        archive.writestr("book/one.smil", one)
        archive.writestr("book/two.smil", two)
        archive.writestr("book/audio/voice.mp3", audio)
        archive.writestr("book/watermark.txt", "personal watermark; unchanged")
        if extra:
            archive.writestr(*extra)
    return DaisyArtifact(path, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())


def prepare(artifact: DaisyArtifact, staging: Path) -> Any:
    from providers.passend_lezen.module.daisy_package import prepare_daisy

    staging.mkdir(mode=0o700)
    return prepare_daisy(artifact, staging)


def test_complete_package_keeps_original_audio_and_orders_repeated_clips(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    original = artifact.path.read_bytes()
    staging = tmp_path / "private"
    result = prepare(artifact, staging)
    manifest = json.loads((staging / "daisy-playback.json").read_text())
    assert result.source_version == artifact.sha256
    assert result.duration_seconds == pytest.approx(0.8)
    assert manifest["schema"] == 2
    assert "archive" not in manifest
    assert manifest["source_version"] == artifact.sha256
    assert manifest["duration_seconds"] == pytest.approx(0.8)
    assert manifest["clips"] == [
        {"file": "audio-000001.mp3", "clip_begin": 0.1, "clip_end": 0.4, "source_start": 0.0, "source_end": 0.3},
        {"file": "audio-000001.mp3", "clip_begin": 0.4, "clip_end": 0.7, "source_start": 0.3, "source_end": 0.6},
        {"file": "audio-000001.mp3", "clip_begin": 0.2, "clip_end": 0.4, "source_start": 0.6, "source_end": 0.8},
    ]
    assert [node.label for node in result.nodes] == ["Hoofdstuk", "Onderdeel", "Slot"]
    assert [node.path for node in result.nodes] == [("Hoofdstuk",), ("Hoofdstuk", "Onderdeel"), ("Slot",)]
    assert [node.start_seconds for node in result.nodes] == pytest.approx([0, 0.3, 0.6])
    assert len({node.node_key for node in result.nodes}) == 3
    assert all(node.node_key.startswith("daisy_") for node in result.nodes)
    assert manifest["nodes"][1]["path"] == ["Hoofdstuk", "Onderdeel"]
    assert set(result.files) == {p.name for p in staging.iterdir()}
    assert b"personal watermark; unchanged" in [p.read_bytes() for p in staging.glob("source-*.bin")]
    for name in result.files:
        assert Path(name).name == name
        assert stat.S_IMODE((staging / name).stat().st_mode) == 0o400
    assert (staging / "audio-000001.mp3").read_bytes() == mp3
    assert artifact.path.read_bytes() == original
    assert not list(staging.glob("*.zip"))
    assert not result.restrictions  # No rights are inferred from a downloaded ZIP.


@pytest.mark.parametrize("defect", [None, "reversed_master", "parallel_audio", "orphan_text"])
def test_master_index_and_text_anchors_into_sequential_audio(tmp_path: Path, mp3: bytes, defect: str | None) -> None:
    artifact = package(tmp_path, mp3)
    path = tmp_path / "indexed.zip"
    refs = ["one.smil", "two.smil"]
    if defect == "reversed_master":
        refs.reverse()
    master = "".join(f'<ref src="{name}"/>' for name in refs)
    text = '<text id="a" src="ncc.html#heading"/>'
    clips = ('<audio src="audio/voice.mp3" clip-end="0.1s"/>'
             '<audio src="audio/voice.mp3" clip-begin="0.1s" clip-end="0.4s"/>')
    if defect != "parallel_audio":
        clips = f"<seq>{clips}</seq>"
    par = f'<par id="intro">{text}{clips}</par>'
    if defect == "orphan_text":
        par = text + f'<par id="intro">{clips}</par>'
    with zipfile.ZipFile(artifact.path) as source, zipfile.ZipFile(path, "w") as archive:
        archive.writestr("book/master.smil", f"<smil><body>{master}</body></smil>")
        for member in source.namelist():
            data = source.read(member)
            if member == "book/ncc.html":
                data = data.replace(b"<h1>", b'<h1 id="heading">', 1)
            if member == "book/one.smil":
                data = data[:data.index(b"<par")] + par.encode() + data[data.index(b'<par id="b"'):]
            archive.writestr(member, data)
    artifact = replace(artifact, path=path, size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    staging = tmp_path / "private"
    if defect:
        with pytest.raises(PLError) as error:
            prepare(artifact, staging)
        assert error.value.reason == "invalid_artifact"
        assert not list(staging.iterdir())
        return
    result = prepare(artifact, staging)
    assert [node.start_seconds for node in result.nodes] == pytest.approx([0, 0.4, 0.7])
    assert result.duration_seconds == pytest.approx(0.9)
    assert (staging / "audio-000001.mp3").read_bytes() == mp3


def test_existing_manifest_is_never_replaced_and_failure_removes_new_files(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    staging = tmp_path / "private"
    staging.mkdir(mode=0o700)
    manifest = staging / "daisy-playback.json"
    manifest.write_text("caller-owned")
    manifest.chmod(0o400)
    from providers.passend_lezen.module.daisy_package import prepare_daisy

    with pytest.raises(PLError) as caught:
        prepare_daisy(artifact, staging)
    assert caught.value.code == "storage_error"
    assert manifest.read_text() == "caller-owned"
    assert list(staging.iterdir()) == [manifest]


@pytest.mark.parametrize("name", [
    "../outside.mp3", "/absolute.mp3", "C:/drive.mp3", "book/../escape.mp3",
    "book\\escape.mp3", "book/audio/voice.mp3", "BOOK/AUDIO/VOICE.MP3",
    "book/audio", "book//collision.mp3", "book/./collision.mp3",
])
def test_unsafe_duplicate_and_colliding_members_never_extract(tmp_path: Path, mp3: bytes, name: str) -> None:
    artifact = package(tmp_path, mp3, extra=(name, mp3))
    with pytest.raises(PLError) as caught:
        prepare(artifact, tmp_path / "private")
    assert caught.value.code == "source_error"
    assert caught.value.reason == "invalid_artifact"
    assert list((tmp_path / "private").iterdir()) == []
    assert not (tmp_path / "outside.mp3").exists()


def test_hash_mismatch_rejected_before_extraction(tmp_path: Path, mp3: bytes) -> None:
    artifact = replace(package(tmp_path, mp3), sha256="0" * 64)
    with pytest.raises(PLError) as caught:
        prepare(artifact, tmp_path / "private")
    assert caught.value.reason == "invalid_artifact"
    assert list((tmp_path / "private").iterdir()) == []


@pytest.mark.parametrize("member", ["book/one.smil", "book/audio/voice.mp3"])
def test_missing_middle_source_reference_is_not_silently_skipped(tmp_path: Path, mp3: bytes, member: str) -> None:
    artifact = package(tmp_path, mp3)
    changed = tmp_path / "incomplete.zip"
    with zipfile.ZipFile(artifact.path) as source, zipfile.ZipFile(changed, "w") as target:
        for info in source.infolist():
            if info.filename != member:
                target.writestr(info, source.read(info))
    artifact = replace(artifact, path=changed, size=changed.stat().st_size, sha256=hashlib.sha256(changed.read_bytes()).hexdigest())
    with pytest.raises(PLError) as caught:
        prepare(artifact, tmp_path / "private")
    assert caught.value.reason == "invalid_artifact"
    assert list((tmp_path / "private").iterdir()) == []


@pytest.mark.parametrize("audio", [b"ID3" + b"\x00" * 300, b"not an mp3"])
async def test_invalid_mp3_is_rejected_even_with_sniffable_header(tmp_path: Path, audio: bytes) -> None:
    artifact = package(tmp_path, audio)
    original = artifact.path.read_bytes()
    staging = tmp_path / "private"
    result = prepare(artifact, staging)
    with pytest.raises(PLError) as caught:
        await result.validation.check_first(staging, 0)
    assert caught.value.code == "source_error"
    assert caught.value.reason == "invalid_artifact"
    assert artifact.path.read_bytes() == original
    with pytest.raises(PLError):
        await result.validation.wait_for("audio-000001.mp3")


async def test_unreferenced_invalid_mp3_also_prevents_complete_package(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3, extra=("book/unreferenced.mp3", b"ID3" + b"\x00" * 300))
    staging = tmp_path / "private"
    result = prepare(artifact, staging)
    await result.validation.check_first(staging, 0)
    with pytest.raises(PLError) as caught:
        await result.validation.finish(staging, lambda done, total: None)
    assert caught.value.reason == "invalid_artifact"
    with pytest.raises(PLError):
        await result.validation.wait_for("audio-000001.mp3")


async def test_decoder_unavailable_is_sanitized(tmp_path: Path, mp3: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = package(tmp_path, mp3)
    monkeypatch.setenv("PATH", str(tmp_path / "no-programs"))
    staging = tmp_path / "private"
    result = prepare(artifact, staging)
    with pytest.raises(PLError) as caught:
        await result.validation.check_first(staging, 0)
    assert caught.value.code == "source_error"
    assert caught.value.reason == "decoder_unavailable"
    assert str(tmp_path) not in str(caught.value)
    with pytest.raises(PLError) as wait:
        await result.validation.wait_for("audio-000001.mp3")
    assert wait.value.reason == "decoder_unavailable"


def test_symlink_members_are_rejected_without_following(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    with zipfile.ZipFile(artifact.path, "a") as archive:
        info = zipfile.ZipInfo("book/link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "../../outside")
    artifact = replace(artifact, size=artifact.path.stat().st_size, sha256=hashlib.sha256(artifact.path.read_bytes()).hexdigest())
    with pytest.raises(PLError) as caught:
        prepare(artifact, tmp_path / "private")
    assert caught.value.reason == "invalid_artifact"
    assert list((tmp_path / "private").iterdir()) == []


def test_private_flat_outputs_and_node_keys_are_deterministic(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    one = prepare(artifact, tmp_path / "one")
    two = prepare(artifact, tmp_path / "two")
    assert one == two
    assert (tmp_path / "one/daisy-playback.json").read_bytes() == (tmp_path / "two/daisy-playback.json").read_bytes()


def test_compressed_member_corruption_returns_sanitized_error(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    compressed = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(artifact.path) as source, zipfile.ZipFile(compressed, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            target.writestr(info.filename, source.read(info))
    with zipfile.ZipFile(compressed) as archive:
        member = archive.getinfo("book/audio/voice.mp3")
        offset = member.header_offset
    data = bytearray(compressed.read_bytes())
    start = offset + 30 + int.from_bytes(data[offset + 26:offset + 28], "little") + int.from_bytes(data[offset + 28:offset + 30], "little")
    data[start] = 0x07  # Reserved DEFLATE block type, not merely a failing MP3 sniff.
    compressed.write_bytes(data)
    artifact = replace(artifact, path=compressed, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    with pytest.raises(PLError) as caught:
        prepare(artifact, tmp_path / "private")
    assert caught.value.reason == "invalid_artifact"
    assert str(tmp_path) not in str(caught.value)
    assert list((tmp_path / "private").iterdir()) == []


async def test_probed_mp3_with_corrupt_middle_fails_full_decode(tmp_path: Path, mp3: bytes) -> None:
    damaged = mp3[:1800] + b"\xff" * 800 + mp3[2600:]
    fixture = tmp_path / "damaged.mp3"
    fixture.write_bytes(damaged)
    # This header/duration-valid file must not pass a metadata-only preparation.
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", str(fixture)], capture_output=True, timeout=15)
    assert probe.returncode == 0
    assert b"duration=" in probe.stdout
    artifact = package(tmp_path, damaged)
    staging = tmp_path / "private"
    result = prepare(artifact, staging)
    with pytest.raises(PLError) as caught:
        await result.validation.finish(staging, lambda done, total: None)
    assert caught.value.reason == "invalid_artifact"
    with pytest.raises(PLError):
        await result.validation.wait_for("audio-000001.mp3")


def test_wrapped_ncc_headings_and_real_page_nodes_keep_hierarchy(tmp_path: Path, mp3: bytes) -> None:
    artifact = package(tmp_path, mp3)
    changed = tmp_path / "wrapped.zip"
    with zipfile.ZipFile(artifact.path) as source, zipfile.ZipFile(changed, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "book/ncc.html":
                text = data.decode().replace("<h1>", "<h1><span>").replace("</h1>", "</span></h1>")
                text = text.replace("</h2>", '</h2><span class="page-normal"><a href="one.smil#b">12</a></span>')
                data = text.encode()
            target.writestr(info, data)
    artifact = replace(artifact, path=changed, size=changed.stat().st_size, sha256=hashlib.sha256(changed.read_bytes()).hexdigest())
    result = prepare(artifact, tmp_path / "private")
    assert [node.label for node in result.nodes] == ["Hoofdstuk", "Onderdeel", "12", "Slot"]
    assert result.nodes[2].kind == "page"
    assert result.nodes[2].path == ("Hoofdstuk", "Onderdeel", "12")
    assert result.nodes[2].start_seconds == pytest.approx(0.3)


def test_caller_owned_zip_is_not_an_asset(tmp_path: Path, mp3: bytes) -> None:
    from providers.passend_lezen.module.daisy_package import prepare_daisy

    artifact = package(tmp_path, mp3)
    staging = tmp_path / "private"
    staging.mkdir(mode=0o700)
    staged = artifact.path.rename(staging / artifact.path.name)
    result = prepare_daisy(replace(artifact, path=staged), staging)
    assert staged.name not in result.files
    assert {path.name for path in staging.iterdir() if path != staged} == set(result.files)


@pytest.mark.parametrize(("begin", "end", "duration"), [
    ("00:00.100", "0.01min", 1.0),
    ("0h", "0.0001h", 0.86),
    ("npt=0.100", "npt=0.600s", 1.0),
])
def test_common_smil_clocks_preserve_exact_source_time(tmp_path: Path, mp3: bytes, begin: str, end: str, duration: float) -> None:
    artifact = package(tmp_path, mp3)
    changed = tmp_path / "clocks.zip"
    with zipfile.ZipFile(artifact.path) as source, zipfile.ZipFile(changed, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "book/one.smil":
                data = data.replace(b"npt=0.1s", begin.encode()).replace(b"npt=0.4s", end.encode())
            target.writestr(info, data)
    artifact = replace(artifact, path=changed, size=changed.stat().st_size, sha256=hashlib.sha256(changed.read_bytes()).hexdigest())
    result = prepare(artifact, tmp_path / "private")
    assert result.duration_seconds == pytest.approx(duration)


def test_private_staging_required_before_any_write(tmp_path: Path, mp3: bytes) -> None:
    from providers.passend_lezen.module.daisy_package import prepare_daisy

    artifact = package(tmp_path, mp3)
    staging = tmp_path / "public"
    staging.mkdir(mode=0o755)
    with pytest.raises(PLError) as caught:
        prepare_daisy(artifact, staging)
    assert caught.value.code == "storage_error"
    assert caught.value.reason == "unsafe_staging"
    assert list(staging.iterdir()) == []
