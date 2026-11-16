"""Dutch music selection against a representative catalog (pure resolution API)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_music_catalog import make_seeds, put

from jaapje.music import (
    WINDOW,
    AlbumId,
    Candidate,
    CandidateKind,
    Catalog,
    ChoiceList,
    ChoicePurpose,
    Choices,
    Clarify,
    ClarifyReason,
    Completeness,
    Exhausted,
    ListeningSelection,
    NotFound,
    PersonRole,
    PlayRequest,
    Resolution,
    Resolved,
    Scope,
    SelectionKind,
    TrackId,
    Unavailable,
    browse,
    choose,
    more,
    resolve,
    scan_library,
)
from jaapje.music.resolve import tokens

NOON = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
NO_RECENCY: dict[TrackId, datetime] = {}

SYM5 = "Symphony No. 5 in C minor, Op. 67"
SYM7 = "Symphony No. 7 in A major, Op. 92"


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> Catalog:
    seeds = make_seeds(tmp_path_factory.getbasetemp())
    root = tmp_path_factory.mktemp("library")

    def add(relpath: str, **fields: object) -> None:
        put(seeds, root, relpath, **fields)

    karajan = {
        "album": "Beethoven Symfonieën",
        "albumartist": "Herbert von Karajan",
        "disctotal": 2,
        "composer": "Ludwig van Beethoven",
        "conductor": "Herbert von Karajan",
        "ensemble": "Berliner Philharmoniker",
    }
    s5 = ["I. Allegro con brio", "II. Andante con moto", "III. Scherzo", "IV. Allegro"]
    for n, name in enumerate(s5, 1):
        add(
            f"Karajan/CD1/{n:02}.flac",
            disc=1,
            tracktotal=6,
            track=n,
            title=f"Symphony No. 5: {name}",
            work=SYM5,
            movement=n,
            movementtotal=4,
            **karajan,
        )
    s7 = ["I. Poco sostenuto", "II. Allegretto", "III. Presto", "IV. Allegro con brio"]
    for n, (disc, track) in enumerate([(1, 5), (1, 6), (2, 1), (2, 2)], 1):
        add(
            f"Karajan/CD{disc}/{track:02}.flac",
            disc=disc,
            track=track,
            tracktotal=6 if disc == 1 else 3,
            title=f"Symphony No. 7: {s7[n - 1]}",
            work=SYM7,
            movement=n,
            movementtotal=4,
            **karajan,
        )
    add("Karajan/CD2/03.flac", disc=2, track=3, tracktotal=3, title="Egmont Overture", **karajan)

    kleiber = {
        "album": "Die Fünfte",
        "albumartist": "Carlos Kleiber",
        "disc": 1,
        "disctotal": 1,
        "tracktotal": 4,
        "composer": "Ludwig van Beethoven",
        "conductor": "Carlos Kleiber",
        "ensemble": "Wiener Philharmoniker",
        "work": SYM5,
        "movementtotal": 4,
    }
    for n, name in enumerate(s5, 1):
        add(f"Kleiber/{n:02}.mp3", track=n, movement=n, title=f"Symphony No. 5: {name}", **kleiber)

    requiem = {
        "album": "Requiem",
        "albumartist": "Karl Böhm",
        "disc": 1,
        "disctotal": 1,
        "tracktotal": 4,
        "composer": "Wolfgang Amadeus Mozart",
        "conductor": "Karl Böhm",
        "ensemble": "Wiener Philharmoniker",
        "work": "Requiem in D minor, K. 626",
        "movementtotal": 4,
    }
    for n, name in enumerate(["Introitus", "Kyrie", "Dies irae"], 1):
        add(f"Mozart/{n:02}.m4a", track=n, movement=n, title=name, **requiem)

    beatles = {
        "album": "Abbey Road",
        "albumartist": "The Beatles",
        "artist": "The Beatles",
        "disc": 1,
        "disctotal": 1,
        "tracktotal": 2,
    }
    add(
        "Beatles/01.mp3",
        track=1,
        title="Come Together",
        composer="John Lennon; Paul McCartney",
        **beatles,
    )
    add("Beatles/02.mp3", track=2, title="Something", composer="George Harrison", **beatles)

    rieu = {"albumartist": "André Rieu", "artist": "André Rieu"}
    add(
        "Rieu/Live/01.flac",
        album="Rieu Live",
        track=1,
        title="Boléro",
        composer="Maurice Ravel",
        **rieu,
    )
    add(
        "Rieu/Live/02.flac",
        album="Rieu Live",
        track=2,
        title="Wiener Blut",
        composer="Johann Strauss",
        **rieu,
    )
    add(
        "Rieu/Romantic/01.m4a",
        album="Romantic Rieu",
        track=1,
        title="The Second Waltz",
        composer="Dmitri Shostakovich",
        **rieu,
    )

    gala = {"album": "Gala", "albumartist": "Various Artists"}
    singers = [
        "Luciano Pavarotti (tenor)",
        "Maria Callas (soprano)",
        "Barbara Hendricks (soprano)",
        "Jessye Norman (soprano)",
    ]
    for n, singer in enumerate(singers, 1):
        add(
            f"Gala/{n:02}.flac",
            track=n,
            title="Ave Maria",
            composer="Franz Schubert",
            performer=singer,
            **gala,
        )
    add(
        "Gala/05.flac",
        track=5,
        title="Méditation",
        composer="Jules Massenet",
        performer="Anne-Sophie Mutter (violin)",
        **gala,
    )
    add(
        "Gala/06.flac",
        track=6,
        title="Something Stupid",
        artist="Robbie Williams",
        composer="Carson Parks",
        **gala,
    )
    add(
        "Gala/07.flac", track=7, title="Also sprach Zarathustra", composer="Richard Strauss", **gala
    )
    add(
        "Gala/08.flac",
        track=8,
        title="Piano Concerto No. 21: II. Andante",
        composer="Wolfgang Amadeus Mozart",
        performer="Mitsuko Uchida (piano)",
        **gala,
    )

    add(
        "Broadway/01.m4a",
        album="Broadway",
        albumartist="Various Artists",
        track=1,
        title="Maria",
        composer="Leonard Bernstein",
        performer="Kiri Te Kanawa (soprano)",
    )
    add(
        "Mahler/01.mp3",
        album="Mahler 2",
        albumartist="New York Philharmonic",
        track=1,
        tracktotal=1,
        disc=1,
        disctotal=1,
        composer="Gustav Mahler",
        conductor="Leonard Bernstein",
        ensemble="New York Philharmonic",
        work="Symphony No. 2 Resurrection",
        movement=1,
        movementtotal=1,
        title="Symphony No. 2",
    )

    add("Kapot/1a.flac", album="Kapot", track=1)
    add("Kapot/1b.flac", album="Kapot", track=1, variant="b")
    return scan_library(root)


def paths(catalog: Catalog, track_ids: tuple[TrackId, ...]) -> list[str]:
    return [catalog.tracks[t].relpath for t in track_ids]


def selected(result: Resolution) -> ListeningSelection:
    assert isinstance(result, Resolved), result
    return result.selection


def listed(result: Resolution | Exhausted) -> ChoiceList:
    assert isinstance(result, Choices), result
    return result.choices


def album_id(catalog: Catalog, title: str) -> AlbumId:
    (match,) = [a.id for a in catalog.albums.values() if a.title == title]
    return match


def ask(
    catalog: Catalog,
    query: str = "",
    recency: dict[TrackId, datetime] | None = None,
    **options: object,
) -> Resolution:
    return resolve(catalog, recency or NO_RECENCY, PlayRequest(query=query, **options))  # type: ignore[arg-type]


def test_dutch_normalization_folds_accents_number_words_and_title_spellings() -> None:
    assert tokens("De Vijfde Symfonie, opus 67") == ("5", "symfonie", "op", "67")
    assert tokens("Symphony No. 5 in C minor, Op. 67") == (
        "symfonie",
        "5",
        "c",
        "minor",
        "op",
        "67",
    )
    assert tokens("Karl Böhm") == tokens("karl bohm")
    assert tokens("5e Sinfonie") == ("5", "symfonie")


def test_single_specific_album_title_resolves_to_the_album_in_track_order(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Abbey Road"))

    assert selection.kind is SelectionKind.ALBUM
    assert paths(catalog, selection.track_ids) == ["Beatles/01.mp3", "Beatles/02.mp3"]
    assert selection.completeness is Completeness.COMPLETE
    assert selection.warnings == ()


def test_exact_track_title_wins_over_a_longer_title_that_contains_it(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Something"))

    assert selection.kind is SelectionKind.TRACK
    assert paths(catalog, selection.track_ids) == ["Beatles/02.mp3"]


def test_spoken_compound_matches_separately_tagged_words(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "pianoconcert 21"))

    assert paths(catalog, selection.track_ids) == ["Gala/08.flac"]


def test_named_work_plays_its_movements_in_movement_order_across_discs(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "zevende symfonie van Beethoven"))

    assert selection.kind is SelectionKind.WORK
    assert paths(catalog, selection.track_ids) == [
        "Karajan/CD1/05.flac",
        "Karajan/CD1/06.flac",
        "Karajan/CD2/01.flac",
        "Karajan/CD2/02.flac",
    ]
    assert selection.recording_id is not None
    assert selection.completeness is Completeness.COMPLETE


def test_title_with_two_recordings_offers_distinguishable_choices_and_the_ordinal_picks_that_one(
    catalog: Catalog,
) -> None:
    choices = listed(ask(catalog, "vijfde symfonie"))

    assert choices.purpose is ChoicePurpose.MATCHES
    assert [c.kind for c in choices.window] == [CandidateKind.RECORDING] * 2
    first, second = choices.window
    assert "Carlos Kleiber" in first.label and "Herbert von Karajan" in second.label
    assert not choices.has_more
    picked = selected(choose(catalog, NO_RECENCY, choices, 2))
    assert picked.recording_id == second.ref
    assert paths(catalog, picked.track_ids)[0] == "Karajan/CD1/01.flac"


def test_more_than_three_matches_page_in_windows_with_ordinals_bound_to_the_spoken_window(
    catalog: Catalog,
) -> None:
    first = listed(ask(catalog, "Ave Maria"))
    second = listed(more(first))
    exhausted = more(second)

    assert WINDOW == 3
    assert len(first.window) == 3 and first.has_more
    assert len(second.window) == 1 and not second.has_more
    assert first.token != second.token
    assert {c.ref for c in first.window}.isdisjoint({c.ref for c in second.window})
    assert isinstance(exhausted, Exhausted) and exhausted.choices == second
    assert "geen andere" in exhausted.message
    one_of_first = selected(choose(catalog, NO_RECENCY, first, 1)).track_ids
    one_of_second = selected(choose(catalog, NO_RECENCY, second, 1)).track_ids
    assert one_of_first == (TrackId(first.window[0].ref),)
    assert one_of_second == (TrackId(second.window[0].ref),)
    invalid = choose(catalog, NO_RECENCY, second, 2)
    assert isinstance(invalid, Clarify) and invalid.reason is ClarifyReason.INVALID_ORDINAL


def test_no_clear_match_offers_near_matches_that_need_consent(catalog: Catalog) -> None:
    choices = listed(ask(catalog, "Abey Rood"))

    assert choices.purpose is ChoicePurpose.NEAR_MATCHES
    assert len(choices.candidates) <= WINDOW
    assert choices.window[0].kind is CandidateKind.ALBUM
    assert choices.window[0].label.startswith("Abbey Road")
    consent = selected(choose(catalog, NO_RECENCY, choices, 1))
    assert consent.kind is SelectionKind.ALBUM


@pytest.mark.parametrize("query", ["Bohemian Rhapsody", "negende symfonie van Beethoven"])
def test_request_without_plausible_catalog_match_is_not_found(catalog: Catalog, query: str) -> None:
    assert isinstance(ask(catalog, query), NotFound)


def test_broad_composer_request_picks_least_recently_played_unit_with_grouped_recency(
    catalog: Catalog,
) -> None:
    recency: dict[TrackId, datetime] = {}
    picks: list[str] = []
    for hour in range(5):
        selection = selected(ask(catalog, "Beethoven", recency))
        picks.append(
            selection.label.split(" van ")[0] + (" Kleiber" if "Kleiber" in selection.label else "")
        )
        recency[selection.track_ids[-1]] = NOON + timedelta(hours=hour)

    assert picks == [
        "Egmont Overture",
        f"{SYM5} Kleiber",
        SYM5,
        SYM7,
        "Egmont Overture",
    ]


def test_broad_composer_request_prefers_complete_material_over_a_known_incomplete_work(
    catalog: Catalog,
) -> None:
    selection = selected(ask(catalog, "Mozart"))

    assert paths(catalog, selection.track_ids) == ["Gala/08.flac"]


def test_known_incomplete_work_warns_and_plays_its_available_movements(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Requiem", scope=Scope.WORK))

    assert selection.kind is SelectionKind.WORK
    assert paths(catalog, selection.track_ids) == [
        "Mozart/01.m4a",
        "Mozart/02.m4a",
        "Mozart/03.m4a",
    ]
    assert selection.completeness is Completeness.INCOMPLETE
    (warning,) = selection.warnings
    assert warning.code == "incomplete_work" and "deel 4 ontbreekt" in warning.message


def test_known_incomplete_album_warns_with_the_missing_track(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Requiem"))

    assert selection.kind is SelectionKind.ALBUM
    (warning,) = selection.warnings
    assert warning.code == "incomplete_album" and "nummer 4 ontbreekt" in warning.message
    assert "compleet" in warning.message


def test_single_track_of_an_incomplete_album_needs_no_warning(catalog: Catalog) -> None:
    selection = selected(ask(catalog, track_number=1, album_context=album_id(catalog, "Requiem")))

    assert selection.kind is SelectionKind.TRACK
    assert selection.warnings == () and selection.completeness is None


def test_album_without_any_playable_track_is_unavailable(catalog: Catalog) -> None:
    assert isinstance(ask(catalog, "Kapot"), Unavailable)


def test_broad_album_artist_request_picks_the_least_recently_played_album(catalog: Catalog) -> None:
    first = selected(ask(catalog, "andre rieu"))
    played = {first.track_ids[0]: NOON}
    second = selected(ask(catalog, "André Rieu", played))

    assert first.kind is SelectionKind.ALBUM and first.label.startswith("Rieu Live")
    assert second.kind is SelectionKind.ALBUM and second.label.startswith("Romantic Rieu")


def test_album_artist_with_conductor_credits_on_the_same_album_selects_that_album(
    catalog: Catalog,
) -> None:
    selection = selected(ask(catalog, "Karl Bohm"))

    assert selection.kind is SelectionKind.ALBUM
    assert selection.label.startswith("Requiem")


@pytest.mark.parametrize(
    ("scope", "kind", "track_count"),
    [(Scope.TRACK, SelectionKind.TRACK, 1), (Scope.WORK, SelectionKind.WORK, 4)],
)
def test_broad_album_artist_request_preserves_explicit_scope(
    catalog: Catalog, scope: Scope, kind: SelectionKind, track_count: int
) -> None:
    selection = selected(ask(catalog, "Herbert von Karajan", scope=scope))

    assert selection.kind is kind
    assert len(selection.track_ids) == track_count
    assert all(path.startswith("Karajan/") for path in paths(catalog, selection.track_ids))


def test_performer_only_match_selects_the_matching_track_not_its_album(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Anne-Sophie Mutter"))

    assert selection.kind is SelectionKind.TRACK
    assert paths(catalog, selection.track_ids) == ["Gala/05.flac"]


def test_name_in_roles_leading_to_different_music_asks_which_role(catalog: Catalog) -> None:
    choices = listed(ask(catalog, "Bernstein"))

    assert choices.purpose is ChoicePurpose.ROLES
    assert [c.label for c in choices.window] == [
        "Leonard Bernstein als componist",
        "Leonard Bernstein als uitvoerende",
    ]
    as_composer = selected(choose(catalog, NO_RECENCY, choices, 1))
    as_performer = selected(choose(catalog, NO_RECENCY, choices, 2))
    assert paths(catalog, as_composer.track_ids) == ["Broadway/01.m4a"]
    assert as_performer.kind is SelectionKind.WORK
    assert paths(catalog, as_performer.track_ids) == ["Mahler/01.mp3"]


def test_explicit_role_resolves_without_role_clarification(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Bernstein", role=PersonRole.CONDUCTOR))

    assert paths(catalog, selection.track_ids) == ["Mahler/01.mp3"]


def test_name_shared_by_several_people_asks_which_person(catalog: Catalog) -> None:
    choices = listed(ask(catalog, "Strauss"))

    assert choices.purpose is ChoicePurpose.PERSONS
    assert [c.label for c in choices.window] == [
        "Johann Strauss (componist)",
        "Richard Strauss (componist)",
    ]
    selection = selected(choose(catalog, NO_RECENCY, choices, 2))
    assert paths(catalog, selection.track_ids) == ["Gala/07.flac"]


def test_two_credited_names_narrow_to_material_credited_with_both(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Beethoven Kleiber"))

    assert selection.kind is SelectionKind.WORK
    assert paths(catalog, selection.track_ids) == [f"Kleiber/{n:02}.mp3" for n in range(1, 5)]


def test_nummer_plays_one_track_while_vanaf_nummer_plays_the_album_remainder(
    catalog: Catalog,
) -> None:
    karajan = album_id(catalog, "Beethoven Symfonieën")

    single = selected(ask(catalog, track_number=5, album_context=karajan))
    remainder = selected(ask(catalog, track_number=5, from_track=True, album_context=karajan))

    assert single.kind is SelectionKind.TRACK
    assert paths(catalog, single.track_ids) == ["Karajan/CD1/05.flac"]
    assert remainder.kind is SelectionKind.ALBUM_REMAINDER
    assert paths(catalog, remainder.track_ids) == [
        "Karajan/CD1/05.flac",
        "Karajan/CD1/06.flac",
        "Karajan/CD2/01.flac",
        "Karajan/CD2/02.flac",
        "Karajan/CD2/03.flac",
    ]


def test_bare_track_number_on_several_discs_asks_which_disc(catalog: Catalog) -> None:
    karajan = album_id(catalog, "Beethoven Symfonieën")

    choices = listed(ask(catalog, track_number=2, from_track=True, album_context=karajan))

    assert choices.purpose is ChoicePurpose.DISCS
    assert [c.label.split(":")[0] for c in choices.window] == ["schijf 1", "schijf 2"]
    remainder = selected(choose(catalog, NO_RECENCY, choices, 2))
    assert remainder.kind is SelectionKind.ALBUM_REMAINDER
    assert paths(catalog, remainder.track_ids) == ["Karajan/CD2/02.flac", "Karajan/CD2/03.flac"]


def test_explicit_disc_and_track_resolve_exactly(catalog: Catalog) -> None:
    karajan = album_id(catalog, "Beethoven Symfonieën")

    selection = selected(ask(catalog, track_number=1, disc_number=2, album_context=karajan))

    assert paths(catalog, selection.track_ids) == ["Karajan/CD2/01.flac"]


def test_track_number_with_a_spoken_album_resolves_inside_that_album(catalog: Catalog) -> None:
    selection = selected(ask(catalog, "Abbey Road", track_number=2))

    assert paths(catalog, selection.track_ids) == ["Beatles/02.mp3"]


def test_track_number_without_album_context_asks_for_the_album(catalog: Catalog) -> None:
    result = ask(catalog, track_number=3)

    assert isinstance(result, Clarify) and result.reason is ClarifyReason.NEED_ALBUM


def test_undeclared_or_ambiguous_track_numbers_are_not_found_or_unavailable(
    catalog: Catalog,
) -> None:
    missing = ask(catalog, track_number=4, album_context=album_id(catalog, "Requiem"))
    ambiguous = ask(catalog, track_number=1, album_context=album_id(catalog, "Kapot"))

    assert isinstance(missing, NotFound)
    assert isinstance(ambiguous, Unavailable)


def test_browsing_lists_albums_in_stable_windows_until_exhausted(catalog: Catalog) -> None:
    first = listed(browse(catalog))
    again = listed(browse(catalog))

    assert first == again
    assert first.purpose is ChoicePurpose.BROWSE
    assert [c.label for c in first.window] == [
        "Abbey Road van The Beatles",
        "Beethoven Symfonieën van Herbert von Karajan",
        "Broadway van Various Artists",
    ]
    pages = [first]
    while pages[-1].has_more:
        pages.append(listed(more(pages[-1])))
    assert sum(len(page.window) for page in pages) == len(catalog.albums) == 10
    assert isinstance(more(pages[-1]), Exhausted)


def test_browsing_by_person_lists_their_works_and_tracks(catalog: Catalog) -> None:
    choices = listed(browse(catalog, "Mozart"))

    labels = [c.label for c in choices.candidates]
    assert any(label.startswith("Requiem in D minor") for label in labels)
    assert any(label.startswith("Piano Concerto No. 21") for label in labels)
    assert all("Mozart" in label for label in labels)


def test_choice_that_disappeared_from_a_newer_catalog_is_unavailable(catalog: Catalog) -> None:
    stale = ChoiceList(
        ChoicePurpose.MATCHES, (Candidate(CandidateKind.TRACK, "trk_gone", "weg"),), 0, 0
    )

    assert isinstance(choose(catalog, NO_RECENCY, stale, 1), Unavailable)


def test_choice_refuses_replaced_audio_under_the_same_recording_reference(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    seeds = make_seeds(tmp_path_factory.getbasetemp())
    fields = {
        "albumartist": "Example Orchestra",
        "work": "Shared Symphony",
        "title": "Opening movement",
        "track": 1,
        "movement": 1,
        "movementtotal": 1,
    }
    for album in ("First", "Second"):
        put(seeds, tmp_path, f"{album}/01.flac", variant="a", album=album, **fields)
    original = scan_library(tmp_path)
    choices = listed(ask(original, "Shared Symphony", scope=Scope.WORK))
    spoken = selected(choose(original, NO_RECENCY, choices, 1))
    assert paths(original, spoken.track_ids) == ["First/01.flac"]

    put(seeds, tmp_path, "First/01.flac", variant="b", album="First", **fields)
    rescanned = scan_library(tmp_path, version=2, previous=original)
    refreshed = listed(ask(rescanned, "Shared Symphony", scope=Scope.WORK))
    assert refreshed.window[0].ref == choices.window[0].ref
    assert selected(choose(rescanned, NO_RECENCY, refreshed, 1)).track_ids != spoken.track_ids

    assert isinstance(choose(rescanned, NO_RECENCY, choices, 1), Unavailable)


def test_stale_album_context_is_unavailable(catalog: Catalog) -> None:
    assert isinstance(ask(catalog, track_number=1, album_context=AlbumId("alb_gone")), Unavailable)


def test_play_request_rejects_vanaf_or_disc_without_a_track_number() -> None:
    with pytest.raises(ValueError):
        PlayRequest(query="x", from_track=True)
    with pytest.raises(ValueError):
        PlayRequest(query="x", disc_number=2)


def test_resolution_reads_recency_but_never_changes_it(catalog: Catalog) -> None:
    recency = {TrackId("trk_x"): NOON}
    ask(catalog, "Beethoven", recency)
    browse(catalog, "Beethoven")

    assert recency == {TrackId("trk_x"): NOON}
