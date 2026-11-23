"""Deterministic target resolution: ids, lists, contexts, bookmarks, neighbors, sequences, queries.

Root ``one``/``all`` cardinality is applied before container expansion. ``one``
with several candidates returns frozen choices, never the first; ``all``
requires exhausted membership or is reported partial. Unknown metadata never
matches. Relative dates resolve in Europe/Amsterdam at invocation.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from .artifacts import ArtifactRecord, ArtifactStore
from .contracts import Json, Unavailable
from .ports import (
    BookQuery,
    EditionContents,
    EditionRequest,
    NewspaperFormat,
    SourceEntity,
    SourceKey,
    SourcePort,
)
from .reader import Reader
from .references import Coverage, References, Selection, entity_id
from .state import HistoryStore, Identity

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
MAX_PAGES = 10
LOCAL_BOOK_FILTERS = {"listening", "offline_ready"}
NEWSPAPER_FILTERS = {
    "groups",
    "exclude_groups",
    "authors",
    "item_types",
    "exclude_item_types",
    "text",
    "listening",
    "offline_ready",
    "duration",
}
NOT_NARRATED_TYPES = {"colofon", "colophon"}


class Clarify(Exception):  # noqa: N818 -- a successful clarification outcome
    """Ambiguity or missing consent: frozen choices and no committed mutation."""

    def __init__(self, reason: str, **details: object) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details: Json = dict(details)


def normalized(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value)).casefold()
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def words(value: object) -> list[str]:
    return re.findall(r"\w+", normalized(value))


def text_matches(query: str, text: str) -> bool:
    """Literal normalized tokens; quoted phrases must be contiguous."""
    tokens = words(text)
    for phrase, term in re.findall(r'"([^"]+)"|(\S+)', query):
        sought = words(phrase or term)
        if not sought:
            continue
        if phrase:
            if not any(tokens[i : i + len(sought)] == sought for i in range(len(tokens))):
                return False
        elif not all(word in tokens for word in sought):
            return False
    return True


def label_matches(label: str, wanted: str, mode: str) -> bool:
    have, want = words(label), words(wanted)
    if mode == "exact":
        return have == want
    return bool(want) and have[: len(want)] == want


def local_date(at: datetime) -> date:
    return at.astimezone(AMSTERDAM).date()


def entity_from_identity(identity: Identity) -> SourceEntity:
    return SourceEntity(
        key=SourceKey(cast(Literal["book"], identity.entity_type), tuple(identity.source_key)),
        label=identity.label,
        metadata={key: value for key, value in {
            "author": identity.author, "edition_version": identity.edition_version,
        }.items() if value is not None},
        publication=identity.publication,
        format=cast(NewspaperFormat | None, identity.format),
        edition_date=date.fromisoformat(identity.edition_date) if identity.edition_date else None,
        version=identity.source_version,
    )


def identity_for(
    entity: SourceEntity,
    *,
    owner_id: str | None = None,
    artifact_id: str | None = None,
    narration: str | None = None,
    version: str | None = None,
) -> Identity:
    identifier = entity_id(entity.key)
    return Identity(
        entity_id=identifier,
        entity_type=entity.key.type,
        owner_id=owner_id or identifier,
        label=entity.label,
        publication=entity.publication,
        format=entity.format,
        edition_date=entity.edition_date.isoformat() if entity.edition_date else None,
        source_key=tuple(entity.key.parts),
        source_version=version or entity.version,
        artifact_id=artifact_id,
        narration=narration,
        author=cast(str | None, entity.metadata.get("author")),
        edition_id=entity_id(SourceKey("edition", entity.key.parts[:3]))
        if entity.key.type in {"article", "group", "edition"} else None,
        edition_version=cast(str | None, entity.metadata.get("edition_version")),
    )


def artifact_entity(record: ArtifactRecord) -> SourceEntity:
    identity = record.identity
    edition = identity.get("edition_date")
    return SourceEntity(
        key=SourceKey(
            cast(Literal["book"], identity["type"]), tuple(identity["source_key"].split("\x1f"))
        ),
        label=identity.get("label", ""),
        metadata={key: identity[key] for key in ("author", "edition_version") if identity.get(key)},
        publication=identity.get("publication") or None,
        format=cast(NewspaperFormat | None, identity.get("format") or None),
        edition_date=date.fromisoformat(edition) if edition else None,
        version=record.source_version,
        duration_seconds=record.duration_seconds,
    )


@dataclass(slots=True)
class BrowseState:
    revision: int = 0
    selection_id: str | None = None
    entity_id: str | None = None
    view: str = "items"
    edition_date: date | None = None
    back: list[tuple[str | None, str | None, str, date | None]] = field(
        default_factory=list[tuple[str | None, str | None, str, date | None]]
    )

    def to_json(self) -> Json:
        return {
            "revision": self.revision,
            "selection_id": self.selection_id,
            "entity_id": self.entity_id,
            "view": self.view,
            "edition_date": self.edition_date.isoformat() if self.edition_date else None,
            "back_depth": len(self.back),
        }


@dataclass(frozen=True, slots=True)
class Playable:
    """One expanded playable member with provenance and navigation scope."""

    entity: SourceEntity
    parent_id: str | None
    navigation_scope: str | None
    node: Json | None = None


class Resolver:
    def __init__(
        self,
        *,
        source: SourcePort,
        refs: References,
        history: HistoryStore,
        artifacts: ArtifactStore,
        reader: Reader,
        browse: BrowseState,
        now: Callable[[], datetime],
    ) -> None:
        self.source = source
        self.refs = refs
        self.history = history
        self.artifacts = artifacts
        self.reader = reader
        self.browse = browse
        self._now = now
        self.contents: dict[str, EditionContents] = {}

    # ------------------------------------------------------------------ entry points
    async def resolve(
        self, target: Json, *, network: bool, at: datetime | None = None
    ) -> Selection:
        """Resolve a validated target; ``network=False`` never calls the source."""
        at = at or self._now()
        if "sequence" in target:
            parts = [
                await self._single(member, network=network, at=at)
                for member in cast(list[Json], target["sequence"])
            ]
            members = [member for part in parts for member in part.members]
            navigation = {k: v for part in parts for k, v in part.navigation_scope.items()}
            complete = all(part.coverage.membership_complete for part in parts)
            coverage = Coverage(
                examined=sum(part.coverage.examined for part in parts),
                matched=len(members),
                unknown=sum(part.coverage.unknown for part in parts),
                inaccessible=sum(part.coverage.inaccessible for part in parts),
                membership_complete=complete,
                scope="sequence",
            )
            return self.refs.select(
                members,
                coverage,
                root_type="sequence",
                scope={"sequence": [part.selection_id for part in parts]},
                navigation_scope=navigation,
            )
        return await self._single(target, network=network, at=at)

    def needs_network(self, target: Json) -> bool:
        if "sequence" in target:
            return any(self.needs_network(cast(Json, row)) for row in target["sequence"])
        if "query" in target:
            query = cast(Json, target["query"])
            return query["collection"] not in {"offline", "listening_history"}
        if "neighbor" in target:
            return cast(Json, target["neighbor"])["unit"] in {"edition", "group", "article"}
        return False

    async def _single(self, target: Json, *, network: bool, at: datetime) -> Selection:
        if "ids" in target:
            return self._ids(cast(list[str], target["ids"]))
        if "selection_id" in target:
            return self.refs.selections.get(cast(str, target["selection_id"]))
        if "list_id" in target:
            choice, picked = self.refs.ordinals(
                cast(str, target["list_id"]), cast(list[int], target["ordinals"])
            )
            parent = self.refs.selections.get(choice.selection_id)
            return self.refs.select(
                picked,
                Coverage(examined=len(picked), matched=len(picked), scope="choice_list"),
                root_type=parent.root_type,
                navigation_scope={
                    k: v for k, v in parent.navigation_scope.items() if k in set(picked)
                },
            )
        if "context" in target:
            return self._context(cast(str, target["context"]))
        if "bookmark_id" in target or "bookmark_name" in target:
            return self._bookmark(target)
        if "neighbor" in target:
            return await self._neighbor(cast(Json, target["neighbor"]), network=network)
        query = cast(Json, target["query"])
        if query["collection"] in {"offline", "listening_history"}:
            return self._local_query(query, at=at)
        if not network:
            raise Unavailable("network_required", alternatives=["pl_browse"])
        if query["kind"] == "books":
            return await self._book_query(query)
        return await self._newspaper_query(query, at=at)

    # ------------------------------------------------------------------ simple selectors
    def _ids(self, ids: list[str]) -> Selection:
        members: list[str] = []
        pinned: dict[str, Json] = {}
        for identifier in ids:
            if self.refs.known(identifier):
                members.append(identifier)
                continue
            record = self.artifacts.get(identifier)
            if record is not None:
                entity = artifact_entity(record)
                member = self.refs.remember(entity)
                members.append(member)
                pinned[member] = identity_for(
                    entity, owner_id=record.owner_id, artifact_id=record.artifact_id,
                    narration=record.narration, version=record.source_version,
                ).to_json()
                continue
            progress = self.history.get(identifier)
            if progress is not None:
                members.append(self.refs.remember(entity_from_identity(progress.identity)))
                continue
            raise Unavailable("expired_reference", reference=identifier)
        return self.refs.select(
            members,
            Coverage(examined=len(members), matched=len(members), scope="ids"),
            root_type="ids",
            scope={"identities": pinned},
        )

    def _context(self, context: str) -> Selection:
        reader = self.reader
        if context == "browse":
            if self.browse.selection_id:
                return self.refs.selections.get(self.browse.selection_id)
            if self.browse.entity_id:
                return self._ids([self.browse.entity_id])
            raise Unavailable("missing_context", context="browse")
        if context in {"playing", "interruption"}:
            item = reader.current
            if context == "interruption":
                anchor = reader.interruption
                if not anchor or item is None or anchor["entity_id"] != item.entity_id:
                    raise Unavailable("missing_context", context=context)
            if item is None:
                raise Unavailable("missing_context", context=context)
            self.refs.remember(entity_from_identity(item.identity))
            scope = {item.entity_id: item.navigation_scope or item.parent_id or item.entity_id}
            return self.refs.select(
                [item.entity_id],
                Coverage(examined=1, matched=1, scope=context),
                root_type=item.identity.entity_type,
                scope={"parent_id": item.parent_id, "range_end": item.range_end},
                navigation_scope=scope,
            )
        if context == "queue":
            if not reader.queue:
                raise Unavailable("missing_context", context="queue")
            for item in reader.queue:
                self.refs.remember(entity_from_identity(item.identity))
            return self.refs.select(
                [item.entity_id for item in reader.queue],
                Coverage(examined=len(reader.queue), matched=len(reader.queue), scope="queue"),
                root_type="queue",
                navigation_scope={
                    item.entity_id: item.navigation_scope or item.parent_id or item.entity_id
                    for item in reader.queue
                },
            )
        plan = self.history.load_plan("last")
        current = cast(Json | None, plan.get("current")) if plan else None
        if current:
            identity = Identity.from_json(cast(Json, current["identity"]))
        else:
            records = self.history.records()
            if not records:
                raise Unavailable("missing_context", context="last_listened")
            identity = records[0].identity
        self.refs.remember(entity_from_identity(identity))
        return self.refs.select(
            [identity.entity_id],
            Coverage(examined=1, matched=1, scope="last_listened"),
            root_type=identity.entity_type,
        )

    def _bookmark(self, target: Json) -> Selection:
        if "bookmark_id" in target:
            bookmark = self.history.bookmark(cast(str, target["bookmark_id"]))
            if bookmark is None:
                raise Unavailable("expired_reference", reference=target["bookmark_id"])
        else:
            found = self.history.find_bookmarks(
                cast(str, target["bookmark_name"]), cast(str | None, target.get("owner_id"))
            )
            if not found:
                raise Unavailable("expired_reference", reference=target["bookmark_name"])
            if len(found) > 1:
                raise Clarify(
                    "duplicate_bookmark_name",
                    candidates=[
                        {"bookmark_id": b.bookmark_id, "name": b.name, "owner_id": b.owner_id}
                        for b in found
                    ],
                )
            bookmark = found[0]
        for member in bookmark.members:
            self.refs.remember(entity_from_identity(member))
        return self.refs.select(
            [member.entity_id for member in bookmark.members],
            Coverage(examined=len(bookmark.members), matched=len(bookmark.members), scope="bookmark"),
            root_type="bookmark",
            scope={
                "bookmark_id": bookmark.bookmark_id,
                "identities": {member.entity_id: member.to_json() for member in bookmark.members},
            },
            position=bookmark.position,
        )

    # ------------------------------------------------------------------ neighbors
    async def _neighbor(self, neighbor: Json, *, network: bool) -> Selection:
        unit, direction, anchor = neighbor["unit"], neighbor["direction"], neighbor["anchor"]
        step = 1 if direction == "next" else -1
        if anchor == "browse":
            if self.browse.selection_id is None or self.browse.entity_id is None:
                raise Unavailable("missing_context", context="browse")
            selection = self.refs.selections.get(self.browse.selection_id)
            if self.browse.entity_id not in selection.members:
                raise Unavailable("missing_context", context="browse")
            index = selection.members.index(self.browse.entity_id) + step
            if not 0 <= index < len(selection.members):
                raise Unavailable("end_of_scope", unit=unit)
            return self._ids([selection.members[index]])
        item = self.reader.current
        if item is None:
            raise Unavailable("missing_context", context=anchor)
        if unit == "book":
            raise Unavailable("end_of_scope", unit="book", detail="no_bounded_book_order")
        if unit in {"part", "chapter"}:
            return self._node_neighbor(unit, step)
        scope = item.navigation_scope
        if scope and scope.startswith("sel_") and unit == "article":
            selection = self.refs.selections.get(scope)
            index = selection.members.index(item.entity_id) + step
            if not 0 <= index < len(selection.members):
                raise Unavailable("end_of_scope", unit=unit)
            return self._ids([selection.members[index]])
        if item.kind != "newspaper" or item.parent_id is None:
            raise Unavailable("end_of_scope", unit=unit)
        if unit == "edition":
            if not network:
                raise Unavailable("network_required")
            entity = self.refs.entity(item.parent_id)
            if entity.publication is None or entity.format is None or entity.edition_date is None:
                raise Unavailable("missing_context", context=anchor)
            discovery = await self.source.discover_editions(
                entity.publication,
                entity.format,
                EditionRequest(mode=direction, anchor_date=entity.edition_date),
            )
            if discovery.outcome == "failed":
                raise Unavailable("availability_unknown", detail=discovery.detail)
            if not discovery.editions:
                raise Unavailable("end_of_scope", unit="edition")
            edition = discovery.editions[0]
            return self._ids([self.refs.remember(edition)])
        contents = await self._contents(item.parent_id, network=network)
        if unit == "article":
            ids = [entity_id(article.key) for article in contents.articles]
            here = item.entity_id
        else:
            ids = [entity_id(group.key) for group in contents.groups]
            article = next(
                (a for a in contents.articles if entity_id(a.key) == item.entity_id), None
            )
            if article is None or article.parent is None:
                raise Unavailable("end_of_scope", unit=unit)
            here = entity_id(article.parent)
        if here not in ids:
            raise Unavailable("end_of_scope", unit=unit)
        index = ids.index(here) + step
        if not 0 <= index < len(ids):
            raise Unavailable("end_of_scope", unit=unit)
        selection = self._ids([ids[index]])
        return self.refs.select(
            selection.members,
            selection.coverage,
            root_type=unit,
            navigation_scope={ids[index]: item.parent_id},
        )

    def _node_neighbor(self, unit: str, step: int) -> Selection:
        item = self.reader.current
        assert item is not None
        record = self.artifacts.get(item.artifact_id) if item.artifact_id else None
        if record is None:
            raise Unavailable("not_offline_ready")
        nodes = [n for n in cast(list[Json], record.metadata.get("nodes", [])) if n["kind"] == unit]
        if not nodes:
            raise Unavailable("unsupported_capability", detail=f"no_{unit}_structure")
        here = self.reader.position() or 0.0
        starts = [float(n["start_seconds"]) for n in nodes]
        index = max((i for i, s in enumerate(starts) if s <= here + 1e-6), default=-1) + step
        if not 0 <= index < len(nodes):
            raise Unavailable("end_of_scope", unit=unit)
        node = nodes[index]
        book = entity_from_identity(item.identity)
        entity = SourceEntity(
            key=SourceKey("node", (*book.key.parts, str(node["node_id"]))),
            label=str(node["label"]),
            parent=book.key,
            metadata={"start_seconds": node["start_seconds"], "path": node.get("path", [])},
        )
        identifier = self.refs.remember(entity)
        return self.refs.select(
            [identifier],
            Coverage(examined=len(nodes), matched=1, scope="book_structure"),
            root_type="node",
            navigation_scope={identifier: item.owner_id},
        )

    async def _contents(self, edition_id: str, *, network: bool) -> EditionContents:
        cached = self.contents.get(edition_id)
        if cached is not None:
            return cached
        if not network:
            raise Unavailable("network_required")
        entity = self.refs.entity(edition_id)
        contents = await self.source.edition_contents(entity.key)
        self._remember_contents(contents)
        return contents

    def _remember_contents(self, contents: EditionContents) -> None:
        edition_id = self.refs.remember(contents.edition)
        for row in (*contents.groups, *contents.articles):
            self.refs.remember(row)
        self.contents[edition_id] = contents

    # ------------------------------------------------------------------ books
    def _check_order(self, query: Json, allowed: set[str]) -> None:
        order = cast(str, query.get("order", "source"))
        if order not in allowed:
            raise Unavailable("unsupported_filter", field="order", value=order, alternatives=sorted(allowed))

    async def _book_query(self, query: Json) -> Selection:
        filters = cast(Json, query.get("filters", {}))
        local = {key: value for key, value in filters.items() if key in LOCAL_BOOK_FILTERS}
        remote = {key: value for key, value in filters.items() if key not in LOCAL_BOOK_FILTERS}
        request = BookQuery(
            collection=query["collection"],
            search=cast(dict[str, str], query.get("search", {})),
            filters=remote,
            order=cast(str, query.get("order", "source")),
        )
        match = cast(str, query.get("match", "one"))
        token: str | None = None
        found: list[SourceEntity] = []
        examined = unknown = inaccessible = 0
        exhausted = False
        as_of: datetime | None = None
        for _page in range(MAX_PAGES if match == "all" else 1):
            page = await self.source.search_books(request, token)
            examined += page.coverage.examined
            unknown += page.coverage.unknown
            inaccessible += page.coverage.inaccessible
            as_of = page.coverage.as_of
            for entity in page.entities:
                verdict = self._local_book_filter(entity, local)
                if verdict is None:
                    unknown += 1
                elif verdict:
                    found.append(entity)
            token = page.next_token
            exhausted = page.coverage.exhausted or token is None
            if exhausted:
                break
        ids = [self.refs.remember(entity) for entity in found]
        coverage = Coverage(
            examined=examined,
            matched=len(ids),
            unknown=unknown,
            inaccessible=inaccessible,
            membership_complete=exhausted and not inaccessible and not unknown,
            as_of=as_of.isoformat() if as_of else None,
            scope=f"books:{query['collection']}",
        )
        return self._cardinality(ids, coverage, match=match, root_type="book", scope=query)

    def _local_book_filter(self, entity: SourceEntity, local: Json) -> bool | None:
        identifier = entity_id(entity.key)
        if "listening" in local:
            record = self.history.get(identifier)
            state = "unheard" if record is None else record.completion
            if state != local["listening"]:
                return False
        if "offline_ready" in local:
            ready = self.artifacts.find(identifier, "book_audio") is not None
            if ready != local["offline_ready"]:
                return False
        return True

    def _cardinality(
        self, ids: list[str], coverage: Coverage, *, match: str, root_type: str, scope: Json
    ) -> Selection:
        selection = self.refs.select(ids, coverage, root_type=root_type, scope=scope)
        if not ids:
            raise Unavailable("no_match", coverage=coverage.to_json())
        if match == "one" and len(ids) > 1:
            choice = self.refs.window(selection, offset=0, limit=5, view="items")
            raise Clarify(
                "ambiguous_target",
                prompt="Meerdere kandidaten; kies er één.",
                selection=selection.to_json(),
                choices=self.choice_projection(choice.list_id),
            )
        return selection

    def choice_projection(self, list_id: str) -> Json:
        choice = self.refs.lists.get(list_id)
        return {
            "list_id": choice.list_id,
            "items": [
                {"ordinal": choice.offset + index + 1, **self.describe(identifier)}
                for index, identifier in enumerate(choice.items)
            ],
            "next_cursor": choice.next_cursor,
        }

    def describe(self, identifier: str) -> Json:
        from .references import describe

        return describe(self.refs.entity(identifier))

    # ------------------------------------------------------------------ newspapers
    def edition_request(self, selector: Json, *, at: datetime) -> EditionRequest:
        mode = cast(str, selector["mode"])
        today = local_date(at)
        if mode == "today":
            return EditionRequest(mode="exact", dates=(today,), local_today=today)
        if mode == "yesterday":
            return EditionRequest(
                mode="exact", dates=(today - timedelta(days=1),), local_today=today
            )
        if mode == "exact":
            return EditionRequest(
                mode="exact",
                dates=tuple(date.fromisoformat(d) for d in cast(list[str], selector["dates"])),
                local_today=today,
            )
        if mode in {"previous", "next"}:
            anchor = selector.get("anchor_date")
            anchor_date = date.fromisoformat(cast(str, anchor)) if anchor else self.browse.edition_date
            if anchor_date is None:
                raise Unavailable("missing_context", context="edition_anchor")
            return EditionRequest(mode=cast(Literal["next"], mode), anchor_date=anchor_date, local_today=today)
        if mode == "before":
            return EditionRequest(
                mode="before", anchor_date=date.fromisoformat(cast(str, selector["date"])), local_today=today
            )
        if mode == "range":
            return EditionRequest(
                mode="range",
                anchor_date=date.fromisoformat(cast(str, selector["from"])),
                through=date.fromisoformat(cast(str, selector["through"])),
                local_today=today,
            )
        return EditionRequest(mode=cast(Literal["latest"], mode), local_today=today)

    async def _newspaper_query(self, query: Json, *, at: datetime) -> Selection:
        self._check_order(query, {"source"})
        filters = cast(Json, query.get("filters", {}))
        unsupported = sorted(set(filters) - NEWSPAPER_FILTERS)
        if unsupported:
            raise Unavailable("unsupported_filter", fields=unsupported, alternatives=sorted(NEWSPAPER_FILTERS))
        publications = tuple(cast(list[str], query.get("publications", [])))
        fmt = cast(NewspaperFormat | None, query.get("format"))
        unit = cast(str, query["unit"])
        match = cast(str, query.get("match", "one"))
        if unit == "publication":
            if filters:
                raise Unavailable("unsupported_filter", fields=sorted(filters), alternatives=[])
            page = await self.source.newspapers(query["collection"], publications, fmt)
            ids = [self.refs.remember(entity) for entity in page.entities]
            coverage = Coverage(
                examined=page.coverage.examined,
                matched=len(ids),
                unknown=page.coverage.unknown,
                inaccessible=page.coverage.inaccessible,
                membership_complete=page.coverage.exhausted,
                as_of=page.coverage.as_of.isoformat(),
                scope=f"newspapers:{query['collection']}",
            )
            selection = self.refs.select(ids, coverage, root_type="publication", scope=query)
            if not ids:
                raise Unavailable("no_match", coverage=coverage.to_json())
            return selection
        if not publications or fmt is None or "edition" not in query:
            raise Unavailable(
                "missing_context", detail="publications_format_and_edition_required"
            )
        request = self.edition_request(cast(Json, query["edition"]), at=at)
        members: list[str] = []
        navigation: dict[str, str] = {}
        examined = matched_unknown = inaccessible = 0
        complete = True
        as_of: str | None = None
        for publication in publications:
            discovery = await self.source.discover_editions(publication, fmt, request)
            as_of = discovery.as_of.isoformat()
            if discovery.outcome == "failed":
                raise Unavailable(
                    "availability_unknown",
                    publication=publication,
                    format=fmt,
                    detail=discovery.detail,
                    as_of=as_of,
                )
            if discovery.outcome == "absent" or not discovery.editions:
                raise Unavailable(
                    "edition_absent",
                    publication=publication,
                    format=fmt,
                    requested=[d.isoformat() for d in request.dates] or request.mode,
                    as_of=as_of,
                )
            editions = list(discovery.editions)
            if request.mode == "exact":
                wanted = set(request.dates)
                editions = [e for e in editions if e.edition_date in wanted]
                if {e.edition_date for e in editions} != wanted:
                    raise Unavailable("edition_absent", publication=publication, format=fmt)
            edition_ids = [self.refs.remember(e) for e in editions]
            if unit == "edition":
                if match == "one" and len(edition_ids) > 1 and request.mode != "exact":
                    selection = self.refs.select(
                        edition_ids,
                        Coverage(examined=len(edition_ids), matched=len(edition_ids)),
                        root_type="edition",
                    )
                    choice = self.refs.window(selection, offset=0, limit=5, view="editions")
                    raise Clarify(
                        "ambiguous_target",
                        prompt="Meerdere edities; kies er één.",
                        choices=self.choice_projection(choice.list_id),
                    )
                members.extend(edition_ids)
                navigation.update({e: e for e in edition_ids})
                examined += len(edition_ids)
                continue
            for edition in editions:
                contents = await self.source.edition_contents(edition.key)
                self._remember_contents(contents)
                complete = complete and contents.complete
                edition_id = entity_id(edition.key)
                picked, seen, unknown, missing = await self._filter_contents(
                    contents, unit=unit, filters=filters
                )
                examined += seen
                matched_unknown += unknown
                inaccessible += missing
                members.extend(picked)
                navigation.update({member: edition_id for member in picked})
        coverage = Coverage(
            examined=examined,
            matched=len(members),
            unknown=matched_unknown,
            inaccessible=inaccessible,
            membership_complete=complete and not inaccessible and not matched_unknown,
            text_complete=None if "text" not in filters else not inaccessible and not matched_unknown,
            as_of=as_of,
            scope=f"newspapers:{query['collection']}:{unit}",
        )
        selection = self.refs.select(
            members, coverage, root_type=unit, scope=query, navigation_scope=navigation
        )
        if not members:
            raise Unavailable("no_match", coverage=coverage.to_json())
        if unit != "edition" and match == "one" and len(members) > 1:
            choice = self.refs.window(selection, offset=0, limit=5, view=unit + "s")
            raise Clarify(
                "ambiguous_target",
                prompt="Meerdere kandidaten; kies er één of vraag om alle.",
                selection=selection.to_json(),
                choices=self.choice_projection(choice.list_id),
            )
        return selection

    async def _filter_contents(
        self, contents: EditionContents, *, unit: str, filters: Json
    ) -> tuple[list[str], int, int, int]:
        """Return (picked ids, examined, unknown, inaccessible) in source order."""
        groups = {group.key: group for group in contents.groups}

        def group_ok(group: SourceEntity | None) -> bool | None:
            if "groups" not in filters and "exclude_groups" not in filters:
                return True
            if group is None:
                return None
            for rule in cast(list[Json], filters.get("exclude_groups", [])):
                if label_matches(group.label, cast(str, rule["label"]), cast(str, rule["match"])):
                    return False
            rules = cast(list[Json], filters.get("groups", []))
            return not rules or any(
                label_matches(group.label, cast(str, r["label"]), cast(str, r["match"]))
                for r in rules
            )

        if unit == "group":
            picked = [entity_id(g.key) for g in contents.groups if group_ok(g)]
            return picked, len(contents.groups), 0, 0
        picked: list[str] = []
        unknown = inaccessible = 0
        for article in contents.articles:
            verdict = group_ok(groups.get(article.parent) if article.parent else None)
            if verdict is None:
                unknown += 1
                continue
            if not verdict:
                continue
            verdict = await self._article_ok(article, filters)
            if verdict == "inaccessible":
                inaccessible += 1
            elif verdict is None:
                unknown += 1
            elif verdict:
                picked.append(entity_id(article.key))
        return picked, len(contents.articles), unknown, inaccessible

    async def _article_ok(self, article: SourceEntity, filters: Json) -> bool | None | str:
        metadata = article.metadata
        if "authors" in filters:
            byline = metadata.get("byline")
            if byline is None:
                return None
            wanted = {normalized(a) for a in cast(list[str], filters["authors"])}
            if normalized(byline) not in wanted:
                return False
        if "item_types" in filters or "exclude_item_types" in filters:
            kind = metadata.get("item_type")
            if kind is None:
                return None
            kind_n = normalized(kind)
            if "item_types" in filters and kind_n not in {
                normalized(t) for t in cast(list[str], filters["item_types"])
            }:
                return False
            if kind_n in {normalized(t) for t in cast(list[str], filters.get("exclude_item_types", []))}:
                return False
        identifier = entity_id(article.key)
        if "listening" in filters:
            record = self.history.get(identifier)
            state = "unheard" if record is None else record.completion
            if state != filters["listening"]:
                return False
        if "offline_ready" in filters:
            ready = self.artifacts.find(identifier, "article_audio") is not None
            if ready != filters["offline_ready"]:
                return False
        if "duration" in filters:
            duration = cast(Json, filters["duration"])
            record = self.artifacts.find(identifier, "article_audio")
            seconds = record.duration_seconds if record else article.duration_seconds
            if seconds is None:
                return None
            if seconds < float(duration.get("min_source_seconds", 0.0)):
                return False
            if seconds > float(duration.get("max_source_seconds", float("inf"))):
                return False
        if "text" in filters:
            text = cast(Json, filters["text"])
            where = cast(str, text["in"])
            if where == "headlines":
                haystack = article.label
            elif where == "metadata":
                haystack = " ".join([article.label, *(str(v) for v in metadata.values())])
            else:
                try:
                    body = await self.source.article_text(article.key)
                except Exception:  # noqa: BLE001 -- counted as inaccessible, never as a miss
                    return "inaccessible"
                if not body.complete:
                    return "inaccessible"
                haystack = " ".join(block.text for block in body.blocks)
            if not text_matches(cast(str, text["query"]), haystack):
                return False
        return True

    # ------------------------------------------------------------------ local collections
    def _local_query(self, query: Json, *, at: datetime) -> Selection:
        self._check_order(query, {"source"})
        filters = cast(Json, query.get("filters", {}))
        supported = {"listening", "offline_ready"}
        if set(filters) - supported:
            raise Unavailable(
                "unsupported_filter", fields=sorted(set(filters) - supported), alternatives=sorted(supported)
            )
        books = query["kind"] == "books"
        unit = "book" if books else cast(str, query.get("unit", "edition"))
        search = cast(Json, query.get("search", {}))
        entities: list[SourceEntity] = []
        if query["collection"] == "offline":
            kinds = {"book_audio"} if books else {"article_audio", "article_text"}
            for record in sorted(self.artifacts.records(), key=lambda r: r.created_at):
                if record.kind in kinds:
                    entities.append(artifact_entity(record))
        else:
            for progress in self.history.records():
                entities.append(entity_from_identity(progress.identity))
        if not books:
            publications = {normalized(p) for p in cast(list[str], query.get("publications", []))}
            fmt = query.get("format")
            entities = [
                e
                for e in entities
                if e.key.type in {"article", "edition"}
                and (not publications or normalized(e.publication or "") in publications)
                and (fmt is None or e.format == fmt)
            ]
            selector = cast(Json | None, query.get("edition"))
            if selector is not None:
                entities = self._local_editions(entities, selector, at=at)
            if unit == "edition":
                editions: dict[tuple[str | None, str | None, date | None], SourceEntity] = {}
                for e in entities:
                    if e.key.type == "edition":
                        editions[(e.publication, e.format, e.edition_date)] = e
                entities = list(editions.values())
            elif unit == "article":
                entities = [e for e in entities if e.key.type == "article"]
        else:
            entities = [e for e in entities if e.key.type == "book"]
        if "title" in search:
            entities = [e for e in entities if text_matches(cast(str, search["title"]), e.label)]
        ids = list(dict.fromkeys(self.refs.remember(e) for e in entities))
        picked = [i for i in ids if self._local_book_filter(self.refs.entity(i), filters)]
        coverage = Coverage(
            examined=len(ids),
            matched=len(picked),
            scope=f"local:{query['collection']}",
            as_of=at.isoformat(),
        )
        return self._cardinality(
            picked, coverage, match=cast(str, query.get("match", "one")), root_type=unit, scope=query
        )

    def _local_editions(self, entities: Sequence[SourceEntity], selector: Json, *, at: datetime) -> list[SourceEntity]:
        dated = [e for e in entities if e.edition_date is not None]
        mode = selector["mode"]
        if mode in {"latest", "all_available"}:
            if mode == "all_available" or not dated:
                return dated
            latest = max(e.edition_date for e in dated if e.edition_date)
            return [e for e in dated if e.edition_date == latest]
        request = self.edition_request(selector, at=at)
        if request.mode == "exact":
            wanted = set(request.dates)
            return [e for e in dated if e.edition_date in wanted]
        if request.mode == "range" and request.anchor_date and request.through:
            low, high = request.anchor_date, request.through
            return [e for e in dated if e.edition_date and low <= e.edition_date <= high]
        raise Unavailable("unsupported_filter", field="edition", value=mode, alternatives=["latest", "exact", "range"])

    # ------------------------------------------------------------------ expansion
    async def expand(self, selection: Selection, *, network: bool) -> tuple[list[Playable], Coverage]:
        """Expand containers to playable members (books, node ranges, narratable articles)."""
        out: list[Playable] = []
        unknown = selection.coverage.unknown
        complete = selection.coverage.membership_complete
        for member in selection.members:
            entity = self.refs.entity(member)
            kind = entity.key.type
            scope = selection.navigation_scope.get(member)
            if kind in {"book", "loan"}:
                out.append(Playable(entity, None, scope or member))
            elif kind == "node":
                out.append(Playable(entity, None, scope, node=dict(entity.metadata)))
            elif kind == "article":
                parent = scope if scope and scope.startswith("pl_ed_") else None
                if parent is None and entity.parent is not None:
                    parent = entity_id(entity.parent)
                out.append(Playable(entity, parent, scope or parent))
            elif kind in {"edition", "group"}:
                edition_id = member if kind == "edition" else (scope or "")
                if kind == "group" and entity.parent is not None:
                    edition_id = entity_id(entity.parent)
                contents = await self._contents(edition_id, network=network)
                complete = complete and contents.complete
                for article in contents.articles:
                    if kind == "group" and article.parent != entity.key:
                        continue
                    item_type = article.metadata.get("item_type")
                    if item_type is not None and normalized(item_type) in NOT_NARRATED_TYPES:
                        continue
                    out.append(Playable(article, edition_id, edition_id))
            else:
                raise Unavailable("wrong_target_type", entity_id=member, type=kind)
        seen: set[str] = set()
        unique: list[Playable] = []
        for playable in out:
            identifier = entity_id(playable.entity.key)
            if identifier not in seen:
                seen.add(identifier)
                unique.append(playable)
        coverage = Coverage(
            examined=len(out) + unknown + selection.coverage.inaccessible,
            matched=len(unique),
            unknown=unknown,
            inaccessible=selection.coverage.inaccessible,
            as_of=selection.coverage.as_of,
            membership_complete=complete,
            scope="expanded",
        )
        return unique, coverage
