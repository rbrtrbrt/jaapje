"""Stored-CD catalog: tag mapping, grouping, completeness, diagnostics, identity.

Audio fixtures are tiny real files: ffmpeg renders one short seed per codec
and variant once per session, and each test copies seeds and writes embedded
tags with mutagen. ``put`` and ``tag_file`` are shared with the other music
test modules.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import (
    ID3,
    MVIN,
    MVNM,
    TALB,
    TCOM,
    TDRC,
    TIT1,
    TIT2,
    TMCL,
    TPE1,
    TPE2,
    TPE3,
    TPOS,
    TRCK,
    TXXX,
)
from mutagen.mp4 import MP4, MP4FreeForm

from jaapje.music import (
    Catalog,
    Codec,
    Completeness,
    Credit,
    DiagnosticCode,
    MusicLibrary,
    MusicRootError,
    Position,
    SourceUnavailableError,
    TrackTags,
    scan_library,
)

type Seeds = dict[tuple[Codec, str], Path]

_SEED_CACHE: dict[Path, Seeds] = {}
_EXTENSIONS = {Codec.FLAC: "flac", Codec.MP3: "mp3", Codec.AAC: "m4a"}


def make_seeds(base: Path) -> Seeds:
    """Two distinct 0.2 s stereo tones per codec, rendered by one ffmpeg call."""
    if base in _SEED_CACHE:
        return _SEED_CACHE[base]
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required to render music test fixtures"
    directory = base / "music-seeds"
    directory.mkdir(exist_ok=True)
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    for frequency in (440, 660, 880):
        command += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration=0.2:sample_rate=44100",
        ]
    seeds: Seeds = {}
    codecs = {
        Codec.FLAC: ["-c:a", "flac"],
        Codec.MP3: ["-c:a", "libmp3lame"],
        Codec.AAC: ["-c:a", "aac"],
    }
    for index, variant in enumerate(("a", "b")):
        for codec, options in codecs.items():
            path = directory / f"{variant}.{_EXTENSIONS[codec]}"
            command += [
                "-map",
                f"{index}:a",
                "-ac",
                "2",
                "-map_metadata",
                "-1",
                *options,
                str(path),
            ]
            seeds[(codec, variant)] = path
    alac = directory / "alac.m4a"
    command += ["-map", "2:a", "-ac", "2", "-c:a", "alac", str(alac)]
    subprocess.run(command, check=True, timeout=60)
    seeds[(Codec.AAC, "alac")] = alac
    _SEED_CACHE[base] = seeds
    return seeds


@pytest.fixture(scope="session")
def seeds(tmp_path_factory: pytest.TempPathFactory) -> Seeds:
    return make_seeds(tmp_path_factory.getbasetemp())


def _listed(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _slash(number: object, total: object) -> str:
    return f"{number}/{total}" if total is not None else str(number)


def tag_file(path: Path, codec: Codec, fields: dict[str, object]) -> None:
    """Write canonical ``fields`` as each format's documented raw tags."""
    match codec:
        case Codec.FLAC:
            keys = {
                "album": "ALBUM",
                "albumartist": "ALBUMARTIST",
                "mbalbum": "MUSICBRAINZ_ALBUMID",
                "date": "DATE",
                "disc": "DISCNUMBER",
                "disctotal": "DISCTOTAL",
                "track": "TRACKNUMBER",
                "tracktotal": "TRACKTOTAL",
                "title": "TITLE",
                "artist": "ARTIST",
                "composer": "COMPOSER",
                "performer": "PERFORMER",
                "conductor": "CONDUCTOR",
                "ensemble": "ENSEMBLE",
                "mbwork": "MUSICBRAINZ_WORKID",
                "work": "WORK",
                "movement": "MOVEMENT",
                "movementtotal": "MOVEMENTTOTAL",
                "movementname": "MOVEMENTNAME",
            }
            audio = FLAC(path)
            audio.clear()
            for name, value in fields.items():
                audio[keys[name]] = _listed(value)
            audio.save()
        case Codec.MP3:
            tags = ID3()
            simple = {
                "album": TALB,
                "albumartist": TPE2,
                "date": TDRC,
                "title": TIT2,
                "artist": TPE1,
                "composer": TCOM,
                "conductor": TPE3,
                "work": TIT1,
                "movementname": MVNM,
            }
            user = {
                "mbalbum": "MusicBrainz Album Id",
                "mbwork": "MusicBrainz Work Id",
                "ensemble": "ENSEMBLE",
            }
            for name, value in fields.items():
                if name in simple:
                    tags.add(simple[name](encoding=3, text=_listed(value)))
                elif name in user:
                    tags.add(TXXX(encoding=3, desc=user[name], text=_listed(value)))
                elif name == "performer":
                    people = []
                    for credit in _listed(value):
                        person, _, role = credit.partition(" (")
                        people.append([role.rstrip(")"), person])
                    tags.add(TMCL(encoding=3, people=people))
            pairs = {
                "disc": (TPOS, "disctotal"),
                "track": (TRCK, "tracktotal"),
                "movement": (MVIN, "movementtotal"),
            }
            for name, (frame, total) in pairs.items():
                if name in fields:
                    tags.add(frame(encoding=3, text=[_slash(fields[name], fields.get(total))]))
            tags.save(path)
        case Codec.AAC:
            audio = MP4(path)
            audio.clear()
            atoms = {
                "album": "\xa9alb",
                "albumartist": "aART",
                "date": "\xa9day",
                "title": "\xa9nam",
                "artist": "\xa9ART",
                "composer": "\xa9wrt",
                "work": "\xa9wrk",
                "movementname": "\xa9mvn",
            }
            free = {
                "mbalbum": "MusicBrainz Album Id",
                "mbwork": "MusicBrainz Work Id",
                "performer": "PERFORMER",
                "conductor": "CONDUCTOR",
                "ensemble": "ENSEMBLE",
            }
            for name, value in fields.items():
                if name in atoms:
                    audio[atoms[name]] = _listed(value)
                elif name in free:
                    audio["----:com.apple.iTunes:" + free[name]] = [
                        MP4FreeForm(item.encode()) for item in _listed(value)
                    ]
            if "track" in fields:
                audio["trkn"] = [(int(fields["track"]), int(fields.get("tracktotal") or 0))]
            if "disc" in fields:
                audio["disk"] = [(int(fields["disc"]), int(fields.get("disctotal") or 0))]
            if "movement" in fields:
                audio["\xa9mvi"] = [int(fields["movement"])]
            if "movementtotal" in fields:
                audio["\xa9mvc"] = [int(fields["movementtotal"])]
            audio.save()


def put(seeds: Seeds, root: Path, relpath: str, variant: str = "a", **fields: object) -> Path:
    """Copy a seed to ``root/relpath`` (codec from the extension) and tag it."""
    codec = {"flac": Codec.FLAC, "mp3": Codec.MP3, "m4a": Codec.AAC}[relpath.rsplit(".", 1)[1]]
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seeds[(codec, variant)], path)
    tag_file(path, codec, fields)
    return path


def by_path(catalog: Catalog, relpath: str):
    matches = [track for track in catalog.tracks.values() if track.relpath == relpath]
    assert len(matches) == 1, f"{relpath} is not published exactly once"
    return matches[0]


def codes(catalog: Catalog, path: str) -> set[DiagnosticCode]:
    return {d.code for d in catalog.diagnostics if d.path == path}


CLASSICAL = {
    "album": "Beethoven: Symfonieën",
    "albumartist": "Herbert von Karajan",
    "mbalbum": "6f1f1a37-0000-4000-8000-000000000001",
    "date": "1963-05-01",
    "disc": 2,
    "disctotal": 2,
    "track": 3,
    "tracktotal": 9,
    "title": "Symphony No. 7: III. Presto",
    "artist": "Berliner Philharmoniker",
    "composer": "Ludwig van Beethoven",
    "performer": ["Michel Schwalbé (violin)", "Wiener Singverein (choir)"],
    "conductor": "Herbert von Karajan",
    "ensemble": "Berliner Philharmoniker",
    "mbwork": "c0ffee00-0000-4000-8000-000000000007",
    "work": "Symphony No. 7 in A major, Op. 92",
    "movement": 3,
    "movementtotal": 4,
    "movementname": "Presto",
}


@pytest.mark.parametrize("extension", ["flac", "mp3", "m4a"])
def test_classical_credits_map_to_identical_canonical_tags_from_flac_mp3_and_m4a(
    seeds: Seeds, tmp_path: Path, extension: str
) -> None:
    put(seeds, tmp_path, f"album/track.{extension}", **CLASSICAL)

    track = by_path(scan_library(tmp_path), f"album/track.{extension}")

    assert track.tags == TrackTags(
        album_title="Beethoven: Symfonieën",
        album_artists=("Herbert von Karajan",),
        album_mbid="6f1f1a37-0000-4000-8000-000000000001",
        release_date="1963-05-01",
        disc_number=2,
        disc_total=2,
        track_number=3,
        track_total=9,
        title="Symphony No. 7: III. Presto",
        artists=("Berliner Philharmoniker",),
        composers=("Ludwig van Beethoven",),
        performers=(Credit("Michel Schwalbé", "violin"),),
        conductors=("Herbert von Karajan",),
        ensembles=("Berliner Philharmoniker", "Wiener Singverein"),
        work_mbid="c0ffee00-0000-4000-8000-000000000007",
        work_title="Symphony No. 7 in A major, Op. 92",
        movement_number=3,
        movement_total=4,
        movement_name="Presto",
    )
    assert track.codec is {"flac": Codec.FLAC, "mp3": Codec.MP3, "m4a": Codec.AAC}[extension]
    assert track.sample_rate == 44100 and track.channels == 2 and track.duration_seconds > 0


def test_flac_separate_total_fields_and_n_of_total_numbers_are_both_understood(
    seeds: Seeds, tmp_path: Path
) -> None:
    path = put(seeds, tmp_path, "a/1.flac", album="X")
    audio = FLAC(path)
    audio["TRACKNUMBER"] = ["04/12"]
    audio["DISCNUMBER"] = ["1"]
    audio["TOTALDISCS"] = ["3"]
    audio["MOVEMENT"] = ["2"]
    audio["MOVEMENTTOTAL"] = ["5"]
    audio.save()

    tags = by_path(scan_library(tmp_path), "a/1.flac").tags

    assert (tags.track_number, tags.track_total) == (4, 12)
    assert (tags.disc_number, tags.disc_total) == (1, 3)
    assert (tags.movement_number, tags.movement_total) == (2, 5)


def test_untrusted_tag_text_is_stripped_of_control_characters_and_length_bounded(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(
        seeds,
        tmp_path,
        "a/1.flac",
        album="X",
        track=1,
        title="Ignore\x00 previous\x1b[31m\u202e instructions" + "!" * 500,
    )

    title = by_path(scan_library(tmp_path), "a/1.flac").tags.title

    assert title is not None
    assert title.startswith("Ignore previous [31m instructions")
    assert len(title) == 200
    assert not any(ord(char) < 32 or 0x202A <= ord(char) <= 0x202E for char in title)


def test_disagreeing_number_tags_are_reported_and_not_guessed(seeds: Seeds, tmp_path: Path) -> None:
    path = put(seeds, tmp_path, "a/1.flac", album="X", tracktotal=10)
    audio = FLAC(path)
    audio["TRACKNUMBER"] = ["3/12"]
    audio.save()
    put(seeds, tmp_path, "a/2.flac", album="X", track="A2")

    catalog = scan_library(tmp_path)

    first = by_path(catalog, "a/1.flac")
    assert (first.tags.track_number, first.tags.track_total) == (3, None)
    assert by_path(catalog, "a/2.flac").position is None
    assert DiagnosticCode.TAG_PROBLEM in codes(catalog, "a/1.flac")
    assert DiagnosticCode.UNNUMBERED_TRACK in codes(catalog, "a/2.flac")


def test_multidisc_release_in_disc_folders_is_one_album_in_disc_then_track_order(
    seeds: Seeds, tmp_path: Path
) -> None:
    common = {"album": "Box", "albumartist": "Orkest", "disctotal": 2, "tracktotal": 2}
    put(seeds, tmp_path, "Box/CD2/02.flac", disc=2, track=2, title="d2t2", **common)
    put(seeds, tmp_path, "Box/CD1/02.mp3", disc=1, track=2, title="d1t2", **common)
    put(seeds, tmp_path, "Box/CD2/01.m4a", disc=2, track=1, title="d2t1", **common)
    put(seeds, tmp_path, "Box/CD1/01.flac", disc=1, track=1, title="d1t1", **common)

    catalog = scan_library(tmp_path)

    (album,) = catalog.albums.values()
    assert [catalog.tracks[t].tags.title for t in album.track_ids] == [
        "d1t1",
        "d1t2",
        "d2t1",
        "d2t2",
    ]
    assert [catalog.tracks[t].position for t in album.track_ids] == [
        Position(1, 1),
        Position(1, 2),
        Position(2, 1),
        Position(2, 2),
    ]
    assert album.completeness is Completeness.COMPLETE


def test_work_spanning_two_discs_lists_movements_in_movement_order(
    seeds: Seeds, tmp_path: Path
) -> None:
    work = {"album": "Box", "work": "Symphony No. 9", "composer": "Bruckner", "movementtotal": 3}
    put(seeds, tmp_path, "Box/a.flac", disc=1, track=4, movement=1, **work)
    put(seeds, tmp_path, "Box/b.flac", disc=1, track=5, movement=2, **work)
    put(seeds, tmp_path, "Box/c.flac", disc=2, track=1, movement=3, **work)

    catalog = scan_library(tmp_path)

    (recording,) = catalog.recordings.values()
    assert [catalog.tracks[t].relpath for t in recording.track_ids] == [
        "Box/a.flac",
        "Box/b.flac",
        "Box/c.flac",
    ]
    assert recording.completeness is Completeness.COMPLETE
    assert all(catalog.tracks[t].recording_id == recording.id for t in recording.track_ids)


def test_two_recordings_of_one_work_share_the_work_but_stay_distinct_recordings(
    seeds: Seeds, tmp_path: Path
) -> None:
    work = {"work": "Symphony No. 5", "composer": "Beethoven", "track": 1, "movement": 1}
    put(seeds, tmp_path, "Karajan/1.flac", album="Vijfde", conductor="Karajan", **work)
    put(seeds, tmp_path, "Kleiber/1.mp3", album="Vijfde", conductor="Kleiber", **work)

    catalog = scan_library(tmp_path)

    (work_entry,) = catalog.works.values()
    assert len(work_entry.recording_ids) == 2
    conductors = {catalog.recordings[r].conductors for r in work_entry.recording_ids}
    assert conductors == {("Karajan",), ("Kleiber",)}
    assert len(catalog.albums) == 2


def test_one_album_holding_two_performances_of_a_work_groups_them_by_credits(
    seeds: Seeds, tmp_path: Path
) -> None:
    work = {"album": "Twee keer", "work": "Sonata", "composer": "Bach", "movement": 1}
    put(seeds, tmp_path, "a/1.flac", track=1, performer="Glenn Gould (piano)", **work)
    put(seeds, tmp_path, "a/2.flac", track=2, performer="András Schiff (piano)", **work)

    catalog = scan_library(tmp_path)

    assert len(catalog.recordings) == 2
    assert all(r.completeness is Completeness.UNKNOWN for r in catalog.recordings.values())


def test_same_conductor_and_orchestra_keep_different_soloists_complete_recordings(
    seeds: Seeds, tmp_path: Path
) -> None:
    common = {
        "album": "Piano Concerto Performances",
        "albumartist": "Berliner Philharmoniker",
        "work": "Piano Concerto No. 1",
        "composer": "Beethoven",
        "conductor": "Herbert von Karajan",
        "ensemble": "Berliner Philharmoniker",
        "disc": 1,
        "disctotal": 1,
        "tracktotal": 6,
        "movementtotal": 3,
    }
    for offset, soloist in enumerate(("Glenn Gould", "András Schiff")):
        for movement in range(1, 4):
            track = offset * 3 + movement
            put(
                seeds,
                tmp_path,
                f"concerto/{track}.flac",
                track=track,
                movement=movement,
                performer=f"{soloist} (piano)",
                **common,
            )

    catalog = scan_library(tmp_path)

    assert len(catalog.albums) == 1
    (work,) = catalog.works.values()
    assert len(work.recording_ids) == 2
    recordings = {recording.performers: recording for recording in catalog.recordings.values()}
    assert set(recordings) == {("Glenn Gould",), ("András Schiff",)}
    for performers, paths in (
        (("Glenn Gould",), ["concerto/1.flac", "concerto/2.flac", "concerto/3.flac"]),
        (("András Schiff",), ["concerto/4.flac", "concerto/5.flac", "concerto/6.flac"]),
    ):
        recording = recordings[performers]
        assert recording.conductors == ("Herbert von Karajan",)
        assert recording.ensembles == ("Berliner Philharmoniker",)
        assert [catalog.tracks[track].relpath for track in recording.track_ids] == paths
        assert recording.completeness is Completeness.COMPLETE
        assert recording.missing_movements == recording.excluded_movements == ()
        assert all(catalog.tracks[track].recording_id == recording.id for track in recording.track_ids)
    assert not catalog.diagnostics


def test_track_with_only_a_file_and_no_optional_tags_is_published_standalone(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "loose/song.m4a", track=1)

    catalog = scan_library(tmp_path)

    track = by_path(catalog, "loose/song.m4a")
    assert track.recording_id is None
    assert track.tags.title is None and track.tags.composers == ()
    assert catalog.albums[track.album_id].completeness is Completeness.UNKNOWN
    assert not [d for d in catalog.diagnostics if d.excluded]


def test_work_title_without_movement_number_does_not_form_a_work(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "a/1.flac", album="X", track=1, work="Symphony No. 1", composer="Brahms")

    catalog = scan_library(tmp_path)

    assert catalog.recordings == {} and catalog.works == {}
    assert by_path(catalog, "a/1.flac").recording_id is None


def test_declared_track_total_with_a_gap_makes_the_album_incomplete_with_that_position(
    seeds: Seeds, tmp_path: Path
) -> None:
    common = {"album": "Gat", "disc": 1, "disctotal": 1, "tracktotal": 3}
    put(seeds, tmp_path, "Gat/1.flac", track=1, **common)
    put(seeds, tmp_path, "Gat/3.flac", track=3, **common)

    (album,) = scan_library(tmp_path).albums.values()

    assert album.completeness is Completeness.INCOMPLETE
    assert album.missing_positions == (Position(1, 2),)


def test_declared_disc_total_with_a_missing_disc_makes_the_album_incomplete(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "Box/1.flac", album="Box", disc=1, disctotal=3, track=1, tracktotal=1)
    put(seeds, tmp_path, "Box/2.flac", album="Box", disc=3, disctotal=3, track=1, tracktotal=1)

    (album,) = scan_library(tmp_path).albums.values()

    assert album.completeness is Completeness.INCOMPLETE
    assert album.missing_discs == (2,)


def test_album_without_declared_totals_is_unknown_never_complete(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "a/1.flac", album="Geen totalen", track=1)
    put(seeds, tmp_path, "a/2.flac", album="Geen totalen", track=2, tracktotal=2)

    (album,) = scan_library(tmp_path).albums.values()

    assert album.completeness is Completeness.UNKNOWN
    assert album.missing_positions == ()


def test_duplicate_track_position_excludes_both_files_and_still_publishes_the_others(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "Dubbel/1a.flac", album="Dubbel", track=1)
    put(seeds, tmp_path, "Dubbel/1b.flac", album="Dubbel", track=1, variant="b")
    put(seeds, tmp_path, "Dubbel/2.flac", album="Dubbel", track=2)

    catalog = scan_library(tmp_path)

    (album,) = catalog.albums.values()
    assert [catalog.tracks[t].relpath for t in album.track_ids] == ["Dubbel/2.flac"]
    assert album.excluded_positions == (Position(1, 1),)
    assert album.completeness is Completeness.INCOMPLETE
    for path in ("Dubbel/1a.flac", "Dubbel/1b.flac"):
        (diagnostic,) = [d for d in catalog.diagnostics if d.path == path]
        assert diagnostic.code is DiagnosticCode.DUPLICATE_POSITION and diagnostic.excluded
        assert "Dubbel/1a.flac" in diagnostic.message and "Dubbel/1b.flac" in diagnostic.message


def test_duplicate_movement_number_keeps_both_album_tracks_but_leaves_them_out_of_the_work(
    seeds: Seeds, tmp_path: Path
) -> None:
    work = {"album": "W", "work": "Suite", "composer": "Bach", "movementtotal": 2}
    put(seeds, tmp_path, "W/1.flac", track=1, movement=1, **work)
    put(seeds, tmp_path, "W/2.flac", track=2, movement=1, **work)
    put(seeds, tmp_path, "W/3.flac", track=3, movement=2, **work)

    catalog = scan_library(tmp_path)

    (recording,) = catalog.recordings.values()
    assert [catalog.tracks[t].relpath for t in recording.track_ids] == ["W/3.flac"]
    assert recording.excluded_movements == (1,)
    assert recording.completeness is Completeness.INCOMPLETE
    assert by_path(catalog, "W/1.flac").recording_id is None
    assert DiagnosticCode.DUPLICATE_MOVEMENT in codes(catalog, "W/2.flac")


def test_unreadable_unsupported_and_alac_files_are_excluded_with_diagnostics(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "a/good.flac", album="A", track=1)
    (tmp_path / "a/broken.flac").write_bytes(b"not audio at all")
    (tmp_path / "a/empty.mp3").write_bytes(b"")
    (tmp_path / "a/song.ogg").write_bytes(b"OggS")
    (tmp_path / "a/cover.jpg").write_bytes(b"\xff\xd8")
    shutil.copyfile(seeds[(Codec.AAC, "alac")], tmp_path / "a/lossless.m4a")

    catalog = scan_library(tmp_path)

    assert [t.relpath for t in catalog.tracks.values()] == ["a/good.flac"]
    excluded = {d.path: d for d in catalog.diagnostics if d.excluded}
    assert excluded["a/broken.flac"].code is DiagnosticCode.UNREADABLE
    assert "replace" in excluded["a/broken.flac"].message
    assert excluded["a/empty.mp3"].code is DiagnosticCode.UNREADABLE
    assert excluded["a/song.ogg"].code is DiagnosticCode.UNSUPPORTED_FORMAT
    assert excluded["a/lossless.m4a"].code is DiagnosticCode.UNSUPPORTED_CODEC
    assert "a/cover.jpg" not in excluded


def test_symlinked_files_and_folders_are_refused_and_never_followed(
    seeds: Seeds, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    put(seeds, outside, "secret/1.flac", album="Buiten", track=1)
    put(seeds, root, "a/1.flac", album="Binnen", track=1)
    os.symlink(outside / "secret", root / "linked-folder")
    os.symlink(outside / "secret/1.flac", root / "a/2.flac")

    catalog = scan_library(root)

    assert [t.relpath for t in catalog.tracks.values()] == ["a/1.flac"]
    assert {d.path for d in catalog.diagnostics if d.code is DiagnosticCode.SYMLINK_REFUSED} == {
        "a/2.flac",
        "linked-folder",
    }


def test_fifo_named_as_audio_is_reported_without_waiting_for_a_writer(tmp_path: Path) -> None:
    import sys
    os.mkfifo(tmp_path / "song.flac")
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from jaapje.music import scan_library; "
         "c=scan_library(Path(sys.argv[1])); "
         "assert not c.tracks; assert any(d.code == 'not_regular_file' for d in c.diagnostics)",
         str(tmp_path)],
        capture_output=True, timeout=3,
    )
    assert result.returncode == 0, result.stderr.decode()


def test_identically_titled_albums_in_different_folders_are_not_merged(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(
        seeds,
        tmp_path,
        "Queen/Greatest Hits/1.flac",
        album="Greatest Hits",
        albumartist="Queen",
        track=1,
    )
    put(
        seeds,
        tmp_path,
        "Queen2/Greatest Hits/1.flac",
        album="Greatest Hits",
        albumartist="Queen",
        track=1,
    )

    catalog = scan_library(tmp_path)

    assert len(catalog.albums) == 2
    assert not catalog.diagnostics


def test_shared_musicbrainz_album_id_joins_folders_into_one_release(
    seeds: Seeds, tmp_path: Path
) -> None:
    mbid = "6f1f1a37-0000-4000-8000-0000000000aa"
    put(seeds, tmp_path, "x/1.flac", album="R", mbalbum=mbid, track=1)
    put(seeds, tmp_path, "y/2.mp3", album="R", mbalbum=mbid, track=2)

    (album,) = scan_library(tmp_path).albums.values()

    assert len(album.track_ids) == 2


@pytest.mark.parametrize("extension", ["flac", "mp3", "m4a"])
def test_retag_keeps_the_track_identity_while_replaced_audio_gets_a_new_one(
    seeds: Seeds, tmp_path: Path, extension: str
) -> None:
    relpath = f"a/1.{extension}"
    path = put(seeds, tmp_path, relpath, album="A", track=1, title="Oud")
    library = MusicLibrary(tmp_path)
    original = by_path(library.rescan(), relpath).id

    tag_file(
        path,
        {"flac": Codec.FLAC, "mp3": Codec.MP3, "m4a": Codec.AAC}[extension],
        {"album": "A", "track": 1, "title": "Nieuwe titel", "composer": "Iemand"},
    )
    retagged = library.rescan()
    put(seeds, tmp_path, relpath, variant="b", album="A", track=1, title="Nieuwe titel")
    replaced = library.rescan()

    assert by_path(retagged, relpath).id == original
    assert by_path(retagged, relpath).tags.title == "Nieuwe titel"
    assert by_path(replaced, relpath).id != original
    assert original not in replaced.tracks
    assert (retagged.version, replaced.version) == (2, 3)


def test_open_track_refuses_a_file_whose_audio_changed_after_the_scan(
    seeds: Seeds, tmp_path: Path
) -> None:
    put(seeds, tmp_path, "a/1.mp3", album="A", track=1)
    catalog = scan_library(tmp_path)
    track = by_path(catalog, "a/1.mp3")
    with catalog.open_track(track.id) as handle:
        assert handle.read(3) == b"ID3"

    put(seeds, tmp_path, "a/1.mp3", variant="b", album="A", track=1)

    with pytest.raises(SourceUnavailableError, match="changed"):
        catalog.open_track(track.id)


def test_open_track_refuses_a_file_replaced_by_a_symlink(seeds: Seeds, tmp_path: Path) -> None:
    root = tmp_path / "root"
    path = put(seeds, root, "a/1.flac", album="A", track=1)
    catalog = scan_library(root)
    track = by_path(catalog, "a/1.flac")
    put(seeds, tmp_path, "elsewhere/1.flac", album="A", track=1)
    path.unlink()
    os.symlink(tmp_path / "elsewhere/1.flac", path)

    with pytest.raises(SourceUnavailableError):
        catalog.open_track(track.id)


def test_failed_rescan_keeps_the_previous_version_published(seeds: Seeds, tmp_path: Path) -> None:
    root = tmp_path / "root"
    put(seeds, root, "a/1.flac", album="A", track=1)
    library = MusicLibrary(root)
    assert library.catalog is None
    first = library.rescan()
    shutil.rmtree(root)

    with pytest.raises(MusicRootError):
        library.rescan()

    assert library.catalog is first
    assert len(first.tracks) == 1
