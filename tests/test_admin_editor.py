"""Administrator edits through the worker and real, script-free HTTP forms (#55)."""

import asyncio
import contextlib
import fcntl
import http.client
import threading
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from google import genai

from jaapje.admin import AdminPanel, _panel
from jaapje.habit_analysis import HabitAnalysis
from jaapje.health import RuntimeHealth
from jaapje.memory import (
    ArticleProgress,
    EditionProgressSnapshot,
    EditRecord,
    HabitObservation,
    HabitSnapshot,
    MarkLine,
    MemoryStore,
    MemoryWorker,
    RenamePerson,
    ResetDomain,
    ResetRecord,
    SourceEvent,
    merge_habits,
    protected_habit_lines,
)
from jaapje.memory._habits import parse_topic
from jaapje.memory._layout import FIXED_TOPICS

NOW = datetime(2026, 10, 20, 9, tzinfo=UTC)
PERSON = "people/_Willem Janssen_Wim_(zoon).md"
PERSON_TEXT = (
    "# Willem Janssen\n- full_name: Willem Janssen\n- aliases: Wim\n- relationship: zoon\n"
    "- phone: +31612345678\n\nKomt op zondag.\n"
)
HABIT = "habits/kranten.md"
NOTE = "notes/42 Tandarts.md"


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    store = MemoryStore(tmp_path / "memory", state_dir=tmp_path / "state")
    assert store.initialize(NOW).status == "ok"
    (store.root / PERSON).write_text(PERSON_TEXT, encoding="utf-8")
    (store.root / NOTE).write_text(
        "# Notitie 42\n- id: 42\n- text: Tandarts belt.\n", encoding="utf-8"
    )
    return store


def current_revision(store: MemoryStore, path: str) -> str:
    raw = store.read_raw(path)
    assert raw.status == "ok" and raw.revision is not None
    return raw.revision


def snapshot(store: MemoryStore) -> HabitSnapshot:
    result = store.read_habits()
    assert isinstance(result, HabitSnapshot)
    return result


def observation(
    current: HabitSnapshot,
    *,
    key: str = "newspaper.morning",
    topic: str = "kranten",
    day: date = date(2026, 10, 18),
    habit_id: str = "h1",
) -> HabitObservation:
    return HabitObservation(
        pattern_key=key,
        topic=topic,
        text="Luistert 's avonds naar de radio."
        if topic == "radio"
        else "Leest 's ochtends Trouw.",
        operation="ADD",
        evidence=(SourceEvent(f"event-{habit_id}-{day}", day),),
        relations={line.line_id: "unrelated" for line in protected_habit_lines(current)},
        new_id=habit_id,
    )


def learn(store: MemoryStore) -> None:
    current = snapshot(store)
    plan = merge_habits(current, [observation(current)], date(2026, 10, 20))
    assert store.publish_habits(plan).outcome == "published"


def test_edit_and_marker_splices_preserve_unrelated_bytes(store: MemoryStore) -> None:
    original = (
        b"# Kranten\r\n\r\n  > - Leest Trouw. _(1x, laatst 2026-10-18)_ "
        b"<!-- habit:id=h1; key=newspaper.morning; dates=2026-10-18; state=active -->\r\n"
        b"\t* xxx  Oude afwijzing.\r\n<!-- bewaar: spaties  -->\r\n"
    )
    path = store.root / HABIT
    path.write_bytes(original)
    # A browser normalizes textarea line endings; untouched lines retain their bytes.
    submitted = original.decode().replace("\r\n", "\n").replace("Leest Trouw.", "Leest NRC.")
    result = store.admin_apply(EditRecord(HABIT, current_revision(store, HABIT), submitted), NOW)
    expected = original.replace(b"Leest Trouw.", b"Leest NRC.")
    assert result.status == "ok"
    assert path.read_bytes() == expected
    edited = parse_topic(expected.decode())[2]
    assert edited.prefix.marker is None
    assert edited.metadata is not None and edited.metadata.habit_id == "h1"

    authoritative = store.admin_apply(MarkLine(HABIT, result.revision or "", 3, "authoritative"), NOW)
    assert authoritative.status == "ok"
    rejected = store.admin_apply(MarkLine(HABIT, authoritative.revision or "", 3, "reject"), NOW)
    marked = path.read_bytes()
    assert rejected.status == "ok"
    assert b"!!! Leest NRC." in marked  # rejecting does not destroy authority
    assert parse_topic(marked.decode())[2].prefix.marker == "rejected"
    assert "Leest NRC" not in str(store.read(HABIT).data)
    restored = store.admin_apply(MarkLine(HABIT, rejected.revision or "", 3, "restore"), NOW)
    assert restored.status == "ok"
    assert path.read_bytes() == marked.replace(b"xxx", b"", 1)
    assert parse_topic(path.read_bytes().decode())[2].prefix.marker == "authoritative"
    assert b"\t* xxx  Oude afwijzing.\r\n<!-- bewaar: spaties  -->\r\n" in path.read_bytes()


def test_noop_save_preserves_bytes_and_new_lines_never_gain_implicit_authority(
    store: MemoryStore,
) -> None:
    path = store.root / HABIT
    original = b"# Kranten\r\n\r\n- xxx Verboden.\r\n- Gewoon.\r\n"
    path.write_bytes(original)
    noop = store.admin_apply(
        EditRecord(HABIT, current_revision(store, HABIT), original.decode().replace("\r\n", "\n")),
        NOW,
    )
    assert noop.status == "ok" and path.read_bytes() == original
    submitted = (
        original.decode()
        .replace("Verboden.", "Nog verboden.")
        .replace("- Gewoon.", "- Gewoon.\r\n  1. Nieuw.")
    )
    saved = store.admin_apply(EditRecord(HABIT, noop.revision or "", submitted), NOW)
    assert saved.status == "ok"
    data = path.read_bytes()
    assert b"- Gewoon.\r\n  1. Nieuw.\r\n" in data
    assert parse_topic(data.decode())[2].prefix.marker == "rejected"
    assert "!!!" not in parse_topic(data.decode())[2].prefix.markers
    restored = store.admin_apply(MarkLine(HABIT, saved.revision or "", 3, "restore"), NOW)
    assert restored.status == "ok"
    assert parse_topic(path.read_bytes().decode())[2].prefix.marker is None


PROPOSAL = (
    "- ??? ~~~ Slikt 's ochtends pillen. _(1x, laatst 2026-10-18)_ "
    "<!-- habit:id=h1; key=health.pills; dates=2026-10-18; state=active -->"
)


@pytest.mark.parametrize("submitted_markers", ["", "???", "~~~"])
def test_raw_editor_preserves_existing_proposal_and_tentative_sigils(
    store: MemoryStore, submitted_markers: str
) -> None:
    path = store.root / HABIT
    path.write_text(f"# Kranten\n{PROPOSAL}\n")
    submitted = f"# Kranten\n{PROPOSAL.replace('??? ~~~', submitted_markers)}\n"
    saved = store.admin_apply(EditRecord(HABIT, current_revision(store, HABIT), submitted), NOW)
    assert saved.status == "ok"
    assert parse_topic(path.read_text())[1].prefix.markers == {"???", "~~~"}
    assert "!!!" not in path.read_text()


def test_accept_and_reject_actions_on_a_proposal(store: MemoryStore) -> None:
    path = store.root / HABIT
    path.write_text(f"# Kranten\n{PROPOSAL}\n")

    rejected = store.admin_apply(MarkLine(HABIT, current_revision(store, HABIT), 2, "reject"), NOW)
    rejected_text = path.read_text()
    restored = store.admin_apply(MarkLine(HABIT, rejected.revision or "", 2, "restore"), NOW)
    accepted = store.admin_apply(MarkLine(HABIT, restored.revision or "", 2, "accept"), NOW)

    assert rejected.status == restored.status == accepted.status == "ok"
    assert rejected_text == f"# Kranten\n{PROPOSAL.replace('???', 'xxx', 1)}\n"
    assert path.read_text() == f"# Kranten\n{PROPOSAL.replace('???', '', 1)}\n"
    (line,) = [line for line in parse_topic(path.read_text()) if line.metadata]
    assert not line.live and line.prefix.markers == {"~~~"}


@pytest.mark.parametrize("with_ids", [False, True])
@pytest.mark.parametrize("explicit_rejection", [False, True])
def test_multiline_edit_keeps_rejection_on_corresponding_habit(
    store: MemoryStore,
    with_ids: bool,
    explicit_rejection: bool,
) -> None:
    metadata = " <!-- habit:id=h1; key=old; dates=2026-10-18; state=active -->" if with_ids else ""
    original = f"# Kranten\r\n- xxx Oud.{metadata}\r\n<!-- bewaar  -->\r\n"
    submitted = (
        "# Kranten\n- Nieuw.\n"
        f"- {'xxx ' if explicit_rejection else ''}Gewijzigd oud.{metadata}\n"
        "<!-- bewaar  -->\n"
    )
    (store.root / HABIT).write_bytes(original.encode())
    saved = store.admin_apply(EditRecord(HABIT, current_revision(store, HABIT), submitted), NOW)
    assert saved.status == "ok"
    data = (store.root / HABIT).read_bytes()
    lines = parse_topic(data.decode())
    assert lines[1].marker is None and lines[1].live
    assert lines[2].marker == "rejected" and not lines[2].live
    assert (
        data
        == (
            "# Kranten\r\n- Nieuw.\r\n"
            f"- xxx Gewijzigd oud.{metadata}\r\n<!-- bewaar  -->\r\n"
        ).encode()
    )


def test_multiline_edit_matches_stable_ids_instead_of_positions(store: MemoryStore) -> None:
    first = " <!-- habit:id=h1; key=first; dates=2026-10-18; state=active -->"
    second = " <!-- habit:id=h2; key=second; dates=2026-10-18; state=active -->"
    original = f"# Kranten\n- xxx Oud.{first}\n- Ander.{second}\n"
    submitted = f"# Kranten\n- Veranderd ander.{second}\n- Nieuw.\n- Veranderd oud.{first}\n"
    (store.root / HABIT).write_text(original)
    saved = store.admin_apply(EditRecord(HABIT, current_revision(store, HABIT), submitted), NOW)
    assert saved.status == "ok"
    lines = parse_topic((store.root / HABIT).read_text())
    assert [line.marker for line in lines[1:-1]] == [
        None,
        None,
        "rejected",
    ]
    assert (store.root / HABIT).read_bytes() == (
        f"# Kranten\n- Veranderd ander.{second}\n- Nieuw.\n"
        f"- xxx Veranderd oud.{first}\n"
    ).encode()


@pytest.mark.parametrize(
    "path",
    [
        PERSON,
        NOTE,
        "books/Een boek_Auteur.md",
        "preferences/_defaults.md",
        HABIT,
        "person-attributes.md",
        "newspapers.md",
    ],
)
def test_editor_covers_every_domain_and_allowlisted_root_files(
    store: MemoryStore, path: str
) -> None:
    target = store.root / path
    if not target.exists():
        target.write_text("# Informatie\n", encoding="utf-8")
    original = target.read_bytes()
    result = store.admin_apply(
        EditRecord(path, current_revision(store, path), original.decode() + "Nieuwe notitie.\n"),
        NOW,
    )
    assert result.status == "ok"
    assert target.read_bytes() == original + b"Nieuwe notitie.\n"


def test_nightly_publish_between_read_and_save_conflicts_without_losing_publication(
    store: MemoryStore,
) -> None:
    revision = current_revision(store, HABIT)
    before = snapshot(store)
    plan = merge_habits(before, [observation(before)], date(2026, 10, 20))
    assert store.publish_habits(plan).outcome == "published"
    published = (store.root / HABIT).read_bytes()

    result = store.admin_apply(EditRecord(HABIT, revision, "# Kranten\nMijn correctie.\n"), NOW)

    assert result.status == "conflict"
    assert result.revision == current_revision(store, HABIT) != revision
    assert (store.root / HABIT).read_bytes() == published


def test_editor_save_invalidates_a_nightly_plan_prepared_before_the_save(
    store: MemoryStore,
) -> None:
    before = snapshot(store)
    plan = merge_habits(before, [observation(before)], date(2026, 10, 20))
    saved = store.admin_apply(
        EditRecord(HABIT, current_revision(store, HABIT), "# Kranten\n- Leest NRC.\n"), NOW
    )
    assert saved.status == "ok"
    protected = (store.root / HABIT).read_bytes()
    assert store.publish_habits(plan).outcome == "invalidated"
    assert (store.root / HABIT).read_bytes() == protected


def test_pin_preserves_note_bytes_and_revision_checked_person_rename_preserves_prose(
    store: MemoryStore,
) -> None:
    note = (store.root / NOTE).read_bytes()
    pinned = store.set_pinned(NOTE, True, revision=current_revision(store, NOTE))
    assert pinned.status == "ok" and pinned.record == "notes/_42 Tandarts.md"
    assert (store.root / pinned.record).read_bytes() == note
    unpinned = store.set_pinned(pinned.record, False, revision=pinned.revision)
    assert unpinned.status == "ok" and (store.root / NOTE).read_bytes() == note

    revision = current_revision(store, PERSON)
    renamed = store.admin_apply(RenamePerson(PERSON, revision, "full_name", "Willem Jansen"), NOW)
    assert renamed.status == "ok" and renamed.record == "people/_Willem Jansen_Wim_(zoon).md"
    assert not (store.root / PERSON).exists()
    text = (store.root / renamed.record).read_text(encoding="utf-8")
    assert "full_name: Willem Jansen" in text
    assert "- phone: +31612345678\n\nKomt op zondag.\n" in text
    # The administrator can correct the authoritative identity a second time.
    again = store.admin_apply(
        RenamePerson(renamed.record, renamed.revision or "", "aliases", "Willy"), NOW
    )
    assert again.status == "ok" and again.record is not None and "_Willy_" in again.record
    stale = store.admin_apply(RenamePerson(again.record, revision, "relationship", "neef"), NOW)
    assert stale.status == "conflict" and stale.revision == again.revision
    prompt = store.session_context(NOW).prompt
    assert again.record in prompt and PERSON not in prompt


def test_whole_body_editor_cannot_bypass_safe_person_identity_rename(store: MemoryStore) -> None:
    result = store.admin_apply(
        EditRecord(PERSON, current_revision(store, PERSON), PERSON_TEXT.replace("Wim", "Willy")),
        NOW,
    )
    assert result.status == "conflict"
    assert (store.root / PERSON).read_text() == PERSON_TEXT


@pytest.mark.parametrize("domain_reset", [False, True])
def test_habit_reset_recreates_empty_topics_and_blocks_pre_reset_evidence(
    store: MemoryStore,
    domain_reset: bool,
) -> None:
    learn(store)
    before = snapshot(store)
    stale_plan = merge_habits(
        before,
        [observation(before, key="radio.night", topic="radio", habit_id="h2")],
        date(2026, 10, 20),
    )
    assert stale_plan.texts  # publication must have real writes to invalidate
    if domain_reset:
        domain = next(item for item in store.admin_overview() if item.name == "habits")
        command = ResetDomain("habits", domain.revision)
    else:
        command = ResetRecord(HABIT, current_revision(store, HABIT))
    reset = store.admin_apply(command, NOW)
    assert reset.status == "ok"
    assert (store.root / HABIT).read_text() == "# Kranten\n"
    assert store.publish_habits(stale_plan).outcome == "invalidated"

    current = snapshot(store)
    old = merge_habits(
        current,
        [
            observation(current, habit_id="h3"),
            observation(current, key="new.wording", habit_id="h4"),
        ],
        date(2026, 10, 21),
    )
    assert not old.texts  # neither a new id nor a new extraction key escapes the floor
    across_topics = merge_habits(
        current,
        [observation(current, key="new.routine", topic="dagritme", habit_id="h5")],
        date(2026, 10, 21),
    )
    assert not across_topics.texts  # record resets also block new topic/key/id combinations
    fresh = merge_habits(
        current,
        [
            observation(
                current,
                key="new.routine",
                topic="dagritme",
                day=date(2026, 10, 21),
                habit_id="h6",
            )
        ],
        date(2026, 10, 22),
    )
    assert fresh.texts  # the floor is not a permanent ban on new observations
    assert store.publish_habits(fresh).outcome == "published"
    restarted = MemoryStore(store.root, state_dir=store.state_dir)
    assert dict(snapshot(restarted).state.scope_floors)  # persisted outside discovery


def test_domain_reset_checks_contents_not_only_filenames_and_recreates_skeleton(
    store: MemoryStore,
) -> None:
    domain = next(item for item in store.admin_overview() if item.name == "preferences")
    defaults = store.root / "preferences/_defaults.md"
    defaults.write_text("# Standaardinstellingen\n- personality: kort\n")
    stale = store.admin_apply(ResetDomain("preferences", domain.revision), NOW)
    assert stale.status == "conflict" and "kort" in defaults.read_text()
    domain = next(item for item in store.admin_overview() if item.name == "preferences")
    reset = store.admin_apply(ResetDomain("preferences", domain.revision), NOW)
    assert reset.status == "ok"
    for topic in FIXED_TOPICS:
        if topic.domain == "preferences":
            assert (
                store.root / topic.domain / topic.initial_filename
            ).read_text() == topic.empty_text
    note_reset = store.admin_apply(ResetRecord(NOTE, current_revision(store, NOTE)), NOW)
    assert note_reset.status == "ok" and not (store.root / NOTE).exists()


@pytest.mark.parametrize("path", ["../secret.md", ".lock", "stray.md", "people/Link.md"])
def test_admin_writes_refuse_paths_outside_safe_memory_records(
    store: MemoryStore, path: str
) -> None:
    secret = store.root.parent / "secret.md"
    secret.write_bytes(b"secret\n")
    (store.root / "people/Link.md").symlink_to(secret)
    (store.root / "stray.md").write_bytes(b"stray\n")
    result = store.admin_apply(EditRecord(path, "sha256:fake", "overwrite"), NOW)
    assert result.status != "ok"
    assert secret.read_bytes() == b"secret\n"
    assert (store.root / "stray.md").read_bytes() == b"stray\n"


def test_admin_writes_share_the_cooperative_maintenance_lock(store: MemoryStore) -> None:
    before = (store.root / PERSON).read_bytes()
    command = EditRecord(PERSON, current_revision(store, PERSON), PERSON_TEXT + "Correctie.\n")
    with (store.root / ".lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = store.admin_apply(command, NOW)
    assert result.status == "unavailable"
    assert (store.root / PERSON).read_bytes() == before


def test_managed_newspaper_projection_allows_annotations_but_refuses_progress_edits_and_reset(
    store: MemoryStore,
) -> None:
    projection = EditionProgressSnapshot(
        provider="passend_lezen", revision=1, publication="NRC", format="ekt",
        edition_id="nrc-2026-10-20", edition_date=NOW.date(), source_version="v1",
        articles=(ArticleProgress(article_id="a1", source_version="v1", artifact_id=None,
                                  title="Artikel", state="finished"),),
        listened_at=NOW,
    )
    result = store.apply_progress_snapshot(projection, NOW)
    assert result.status in {"applied", "rebuilt"}
    raw = store.read_raw("newspapers.md")
    assert raw.status == "ok"
    saved = store.admin_apply(
        EditRecord(raw.path, raw.revision or "", raw.text + "Eigen aantekening.\n"), NOW
    )
    assert saved.status == "ok"
    annotated = store.read_raw(raw.path)
    assert annotated.text == raw.text + "Eigen aantekening.\n"
    refused = store.admin_apply(
        EditRecord(raw.path, annotated.revision or "", annotated.text.replace("Artikel", "Vervalsing")),
        NOW,
    )
    assert refused.status == "protected"
    assert store.admin_apply(ResetRecord(raw.path, annotated.revision or ""), NOW).status == "protected"
    assert store.read_raw(raw.path).text == annotated.text


def test_raw_save_preserves_sigils_and_accept_only_removes_proposal_marker(store: MemoryStore) -> None:
    original = "# Kranten\n  > - ??? ~~~ !!! Voorstel.\n"
    (store.root / HABIT).write_text(original)
    saved = store.admin_apply(
        EditRecord(HABIT, current_revision(store, HABIT), original.replace("Voorstel", "Correctie")), NOW
    )
    assert saved.status == "ok"
    assert store.read_raw(HABIT).text == original.replace("Voorstel", "Correctie")
    accepted = store.admin_apply(MarkLine(HABIT, saved.revision or "", 2, "accept"), NOW)
    assert accepted.status == "ok"
    assert store.read_raw(HABIT).text == "# Kranten\n  > -  ~~~ !!! Correctie.\n"



class Forms(HTMLParser):
    """Read actual form actions/revisions, rather than hardcoding an alternative write path."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[tuple[str, dict[str, str], list[str]]] = []
        self.current: tuple[str, dict[str, str], list[str]] | None = None
        self.textarea: str | None = None
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form":
            self.current = (attributes.get("action") or "", {}, [])
            self.forms.append(self.current)
        if self.current is None:
            return
        if tag == "input" and attributes.get("type") == "hidden":
            self.current[1][attributes.get("name") or ""] = attributes.get("value") or ""
        if tag == "button" and attributes.get("name") == "action":
            self.current[2].append(attributes.get("value") or "")
        if tag == "textarea":
            self.textarea = attributes.get("name") or ""
            self.current[1][self.textarea] = ""

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.textarea is not None:
            self.current[1][self.textarea] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea":
            if self.current is not None and self.textarea is not None:
                # HTML parsing discards a textarea's first newline.
                self.current[1][self.textarea] = self.current[1][self.textarea].removeprefix("\n")
            self.textarea = None
        if tag == "form":
            self.current = None

    def action(self, action: str) -> tuple[str, dict[str, str]]:
        path, fields, _ = next(form for form in self.forms if action in form[2])
        return path, {**fields, "action": action}


def request(
    port: int,
    path: str,
    *,
    fields: Mapping[str, str] | None = None,
    origin: str | None = "same-origin",
) -> tuple[int, str, dict[str, str]]:
    headers = {}
    body = None
    if fields is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        if origin is not None:
            headers["Sec-Fetch-Site"] = origin
        body = urlencode(fields).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST" if fields is not None else "GET", path, body, headers)
        response = connection.getresponse()
        return response.status, response.read().decode(), dict(response.getheaders())
    finally:
        connection.close()


@contextlib.asynccontextmanager
async def serving(store: MemoryStore) -> AsyncIterator[tuple[AdminPanel, MemoryWorker]]:
    worker = MemoryWorker(store, clock=lambda: NOW)
    health = RuntimeHealth()
    panel = AdminPanel(
        health,
        health.snapshot,
        worker,
        analysis=HabitAnalysis(worker, None, genai.Client),
        loop=asyncio.get_running_loop(),
    )
    assert panel.start("lo", 0)
    try:
        yield panel, worker
    finally:
        await panel.close()
        await worker.close()


def test_real_forms_edit_reject_restore_pin_and_rename_and_refresh_context(
    store: MemoryStore,
) -> None:
    learn(store)

    async def scenario() -> None:
        async with serving(store) as (panel, worker):

            async def fetch(path: str, **kwargs):
                return await asyncio.to_thread(request, panel.port, path, **kwargs)

            status, html, headers = await fetch("/memory/" + quote(PERSON, safe="/"))
            assert status == 200 and "default-src 'none'" in headers["Content-Security-Policy"]
            target, fields = Forms(html).action("save")
            fields["text"] = fields["text"].replace("+31612345678", "+31687654321")
            status, html, _ = await fetch(target, fields=fields)
            assert status == 200 and "- phone: +31687654321" in html
            target, fields = Forms(html).action("rename")
            fields.update(attribute="aliases", value="Willy")
            status, html, _ = await fetch(target, fields=fields)
            assert status == 200 and "Willy" in html

            status, html, _ = await fetch("/memory/" + HABIT)
            target, fields = Forms(html).action("reject")
            # First row is the heading; choose the machine habit's physical line.
            fields["line"] = "2"
            status, html, _ = await fetch(target, fields=fields)
            assert status == 200 and "xxx" in html
            assert "Trouw" not in str((await worker.read(HABIT)).data)
            target, fields = Forms(html).action("restore")
            fields["line"] = "2"
            status, html, _ = await fetch(target, fields=fields)
            # A new habit is tentative (~~~): hidden until corroborated or accepted.
            assert status == 200 and "Trouw" not in str((await worker.read(HABIT)).data)
            target, fields = Forms(html).action("clear_tentative")
            assert fields["line"] == "2"  # offered only on the ~~~ line
            status, _, _ = await fetch(target, fields=fields)
            assert status == 200 and "Trouw" in str((await worker.read(HABIT)).data)

            status, html, _ = await fetch("/memory/" + quote(NOTE, safe="/"))
            target, fields = Forms(html).action("pin")
            status, _, _ = await fetch(target, fields=fields)
            assert status == 200
            context = await worker.session_context()
            assert context is not None
            assert "- phone: +31687654321" in context.prompt
            assert "Willy" in context.prompt and "### notes/_42 Tandarts.md" in context.prompt
            status, html, _ = await fetch("/preferences")
            assert status == 200 and "habits/kranten.md" in html and PERSON not in html

    asyncio.run(scenario())


def test_http_stale_editor_shows_current_revision_and_keeps_unsaved_proposal(
    store: MemoryStore,
) -> None:
    async def scenario() -> None:
        async with serving(store) as (panel, worker):
            _, html, _ = await asyncio.to_thread(request, panel.port, "/memory/" + HABIT)
            target, stale = Forms(html).action("save")
            stale["text"] += "Mijn oude voorstel.\n"
            current = await worker.admin_apply(
                EditRecord(HABIT, stale["revision"], "# Kranten\nNieuw.\n")
            )
            assert current.status == "ok" and current.revision is not None
            status, conflict, _ = await asyncio.to_thread(request, panel.port, target, fields=stale)
            assert status == 409 and current.revision in conflict
            assert "Niet opgeslagen voorstel" in conflict and "Mijn oude voorstel." in conflict
            assert "Nieuw." in conflict
            assert "Mijn oude voorstel" not in (store.root / HABIT).read_text()

    asyncio.run(scenario())


def test_reset_forms_require_explicit_confirmation_and_reject_cross_site_posts(
    store: MemoryStore,
) -> None:
    async def scenario() -> None:
        async with serving(store) as (panel, _):
            target = "/memory/" + quote(NOTE, safe="/")
            _, html, _ = await asyncio.to_thread(request, panel.port, target)
            target, fields = Forms(html).action("reset")
            status, _, _ = await asyncio.to_thread(request, panel.port, target, fields=fields)
            assert status == 400 and (store.root / NOTE).exists()
            fields["confirm"] = "reset"
            for origin in ("cross-site", None):
                status, _, _ = await asyncio.to_thread(
                    request,
                    panel.port,
                    target,
                    fields=fields,
                    origin=origin,
                )
                assert status == 403 and (store.root / NOTE).exists()
            status, _, _ = await asyncio.to_thread(request, panel.port, target, fields=fields)
            assert status == 200 and not (store.root / NOTE).exists()
            status, html, _ = await asyncio.to_thread(request, panel.port, "/reset/preferences")
            assert status == 200
            target, fields, _ = Forms(html).forms[0]
            fields["confirm"] = "reset"
            status, _, _ = await asyncio.to_thread(request, panel.port, target, fields=fields)
            assert status == 200

    asyncio.run(scenario())


def test_panel_write_deadline_preserves_proposal_and_reports_uncertainty(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = threading.Event(), threading.Event()
    apply = store.admin_apply

    def delayed(command, now):
        started.set()
        assert release.wait(5)
        return apply(command, now)

    async def scenario() -> None:
        async with serving(store) as (panel, worker):
            _, html, _ = await asyncio.to_thread(request, panel.port, "/memory/" + HABIT)
            target, fields = Forms(html).action("save")
            fields["text"] += "- Mijn correctie <blijft>.\n"
            monkeypatch.setattr(store, "admin_apply", delayed)
            monkeypatch.setattr(_panel, "RESPONSE_TIMEOUT_SECONDS", 0.05)
            try:
                pending = asyncio.create_task(
                    asyncio.to_thread(request, panel.port, target, fields=fields)
                )
                assert await asyncio.to_thread(started.wait, 2)
                status, uncertain, _ = await pending
                assert status == 503 and "Uitkomst onzeker" in uncertain
                assert "Ingediend voorstel — opslag onzeker" in uncertain
                assert "Mijn correctie &lt;blijft&gt;." in uncertain
                assert "herlaad de actuele inhoud" in uncertain
                assert "probeer opnieuw" not in uncertain and "<form" not in uncertain
                assert "Niet opgeslagen voorstel" not in uncertain
            finally:
                release.set()
            current = await worker.read_raw(HABIT)
            assert current.status == "ok" and "Mijn correctie <blijft>." in current.text

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", [False, True])
def test_panel_refresh_deadline_preserves_known_save_outcome_and_proposal(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    conflict: bool,
) -> None:
    started, release = threading.Event(), threading.Event()
    read = store.read_raw

    def delayed(path):
        started.set()
        assert release.wait(5)
        return read(path)

    async def scenario() -> None:
        async with serving(store) as (panel, worker):
            _, html, _ = await asyncio.to_thread(request, panel.port, "/memory/" + HABIT)
            target, fields = Forms(html).action("save")
            fields["text"] += "- Mijn voorstel.\n"
            if conflict:
                changed = await worker.admin_apply(
                    EditRecord(HABIT, fields["revision"], "# Kranten\n- Andere correctie.\n")
                )
                assert changed.status == "ok"
            monkeypatch.setattr(store, "read_raw", delayed)
            monkeypatch.setattr(_panel, "RESPONSE_TIMEOUT_SECONDS", 0.05)
            try:
                pending = asyncio.create_task(
                    asyncio.to_thread(request, panel.port, target, fields=fields)
                )
                assert await asyncio.to_thread(started.wait, 2)
                status, outcome, _ = await pending
                assert status == (409 if conflict else 200)
                assert "niet worden herladen" in outcome and "Mijn voorstel." in outcome
                assert "herlaad" in outcome.lower() and "<form" not in outcome
                assert "probeer opnieuw" not in outcome and "Uitkomst onzeker" not in outcome
                if conflict:
                    assert "Niet opgeslagen voorstel" in outcome
                    assert "Dit bestand is gewijzigd of verwijderd" in outcome
                else:
                    assert "Wijziging opgeslagen" in outcome and "Opgeslagen." in outcome
                    assert "Niet opgeslagen voorstel" not in outcome
            finally:
                release.set()
            current = await worker.read_raw(HABIT)
            assert current.status == "ok"
            assert ("Mijn voorstel." in current.text) is not conflict

    asyncio.run(scenario())


@pytest.mark.parametrize("domain_reset", [False, True])
def test_panel_refresh_deadline_does_not_erase_successful_reset(
    store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    domain_reset: bool,
) -> None:
    release = threading.Event()
    overview = store.admin_overview

    def delayed():
        assert release.wait(5)
        return overview()

    async def scenario() -> None:
        async with serving(store) as (panel, _):
            path = "/reset/preferences" if domain_reset else "/memory/" + quote(NOTE, safe="/")
            _, html, _ = await asyncio.to_thread(request, panel.port, path)
            if domain_reset:
                target, fields, _ = Forms(html).forms[0]
            else:
                target, fields = Forms(html).action("reset")
            fields["confirm"] = "reset"
            monkeypatch.setattr(store, "admin_overview", delayed)
            monkeypatch.setattr(_panel, "RESPONSE_TIMEOUT_SECONDS", 0.05)
            try:
                status, outcome, _ = await asyncio.to_thread(
                    request,
                    panel.port,
                    target,
                    fields=fields,
                )
                assert status == 200 and "Wijziging opgeslagen" in outcome
                assert "niet worden herladen" in outcome and "probeer opnieuw" not in outcome
                assert "Uitkomst onzeker" not in outcome
            finally:
                release.set()
            if domain_reset:
                assert (store.root / "preferences/_defaults.md").read_text() == (
                    "# Standaardinstellingen\n"
                )
            else:
                assert not (store.root / NOTE).exists()

    asyncio.run(scenario())


def test_explicit_rejection_does_not_spill_to_similar_inserted_prose(
    store: MemoryStore,
) -> None:
    (store.root / HABIT).write_text("# Kranten\n- xxx Leest Trouw.\n")
    submitted = "# Kranten\n- Leest Trouw als hij erom vraagt.\n- xxx Radio uitzetten.\n"
    saved = store.admin_apply(EditRecord(HABIT, current_revision(store, HABIT), submitted), NOW)
    assert saved.status == "ok"
    lines = parse_topic((store.root / HABIT).read_text())
    assert lines[1].marker is None and lines[1].live
    assert lines[2].marker == "rejected" and not lines[2].live
