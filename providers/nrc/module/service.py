"""Seven voice tools over edition discovery, durable local audio and reading state.

Remote work belongs to bounded background jobs. Local controls never await it.
Selections and spoken choice ordinals are immutable; browsing and playback own
separate contexts, revisions and lifetimes.
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from .contracts import Json, NRCError, Unavailable
from .media import Media
from .media_text import MODEL, STYLES, VOICES
from .player import Player
from .source import Source
from .state import Journal
from .validation import invalid, validate


def identifier(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def now() -> str:
    return datetime.now(UTC).isoformat()


def normalized(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value)).casefold()
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def words(value: object) -> list[str]:
    return re.findall(r"\w+", normalized(value))


def text_matches(query: str, text: str) -> bool:
    tokens = words(text)
    terms = re.findall(r'"([^"]+)"|(\S+)', query)
    for phrase, term in terms:
        sought = words(phrase or term)
        if not sought:
            continue
        if phrase:
            if not any(tokens[i : i + len(sought)] == sought for i in range(len(tokens))):
                return False
        elif not all(word in tokens for word in sought):
            return False
    return True


def public(value: Any) -> Any:
    """Keep private files, auth data and pinned licensed transcripts out of results."""
    if isinstance(value, dict):
        row = cast(Json, value)
        hidden = {"path", "paths", "input_text", "transcript", "cookies", "password", "api_key"}
        if "artifact_id" in row and "complete" in row:
            hidden |= {"chunks", "input_blocks"}
        return {
            key: public(item)
            for key, item in row.items()
            if key not in hidden and not key.startswith("_")
        }
    if isinstance(value, list):
        return [public(item) for item in cast(list[Any], value)]
    return value


class NRCProvider:
    """State owner for the seven tools; one instance per running voice assistant."""

    def __init__(self, source: Source, media: Media, player: Player, root: Path) -> None:
        self.source, self.media, self.player = source, media, player
        self.journal = Journal(root)
        self.events: asyncio.Queue[Json] = asyncio.Queue(maxsize=64)
        self.selections: dict[str, Json] = {}
        self.lists: dict[str, Json] = {}
        self.cursors: dict[str, Json] = {}
        self.jobs: dict[str, Json] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.delivery_tasks: set[asyncio.Task[None]] = set()
        self.confirmations: dict[str, Json] = {}
        self.browse: Json = {"revision": 0, "open_trail": [], "pending_clarification": None}
        self.back_stack: list[Json] = []
        self.current: Json | None = None
        self.queue: list[Json] = []
        self.interruption: Json | None = None
        self.playback_revision = 0
        self.generation = 0
        self.pending: Json | None = None
        self.autoplay = False
        self.conversing = False
        self.after_article = "stop"
        self.skip_policy: list[str] = []
        self.speed, self.volume = 1.0, 1.0
        self.plan_id: str | None = None
        self.plan_selection: Json | None = None
        self.waiting = False
        self.timer: Json | None = None
        self.timer_task: asyncio.Task[None] | None = None
        self.replay_task: asyncio.Task[None] | None = None
        self.replay_anchor: float | None = None
        self.advance_task: asyncio.Task[None] | None = None
        self.start_task: asyncio.Task[None] | None = None
        self._last_checkpoint = 0.0
        self._closed = False
        self._history_suppressed: set[str] = set()
        self._queue_lock = asyncio.Lock()
        self.player.on_end = self._ended
        self.player.on_progress = self._progress

    @property
    def is_playing(self) -> bool:
        return self.player.is_playing

    def _result(self, **values: Any) -> Json:
        return {
            "status": "ready",
            "warnings": [],
            "browse_revision": self.browse["revision"],
            "playback_revision": self.playback_revision,
            **values,
        }

    def _clarify(self, reason: str, **details: Any) -> Json:
        result = self._result(
            status="needs_clarification", reason=reason, operation_committed=False, **details
        )
        self.browse["pending_clarification"] = copy.deepcopy(result)
        return result

    async def call(self, name: str, args: Json, *, function_call_id: str | None = None) -> Json:
        operation_id = identifier("op")
        if type(args) is not dict:
            return NRCError("nrc.argument", "NRC-argumenten moeten een object zijn.").envelope()
        mutating = name in {"nrc_listen", "nrc_control"} or (
            name in {"nrc_browse", "nrc_library", "nrc_history"}
            and args.get("action") not in {"show", "estimate", "check_fidelity", "compare_excerpt"}
        )
        before_revision = (self.browse["revision"], self.playback_revision)
        try:
            validate(name, args)
            if self._closed:
                raise Unavailable("provider_closed")
            frozen = copy.deepcopy(args)
            if name == "nrc_control":
                result = self._control(frozen)
            elif name == "nrc_status":
                result = self._status(frozen)
            elif name == "nrc_history":
                result = self._history(frozen)
            elif name == "nrc_browse" and (
                args.get("action") == "back" or args.get("list_id") or args.get("cursor")
            ):
                result = self._browse_local(frozen)
            elif name == "nrc_library" and args["action"] in {"delete", "check_fidelity"}:
                result = self._library_local(frozen)
            else:
                # Freeze deictic references before another tool changes context.
                if name == "nrc_inspect":
                    frozen["_signature"] = self._inspect_signature(args)
                if "target" in frozen:
                    frozen["_original_target"] = copy.deepcopy(frozen["target"])
                    if name == "nrc_library" and args.get("format") == "pdf":
                        frozen["_pdf_edition"] = (
                            frozen["target"].get("context") == "browse"
                            and not self.browse.get("article_id")
                            and not self.browse.get("section")
                            and not self.browse.get("page_id")
                        )
                    frozen["target"] = self._freeze_target(frozen["target"])
                if "target" in frozen and not self._needs_remote(frozen["target"]):
                    selection = self._resolve_local(frozen["target"])
                    frozen["target"] = {"selection_id": selection["selection_id"]}
                    frozen["_resolved"] = selection
                if name == "nrc_listen":
                    preflight = self._listen_preflight(frozen)
                    if preflight is not None:
                        return public({**preflight, "operation_id": operation_id})
                result = self._submit(name, frozen, operation_id, function_call_id)
            return public({**result, "operation_id": operation_id})
        except Unavailable as exc:
            return public(
                {
                    **self._result(**exc.result()),
                    "operation_id": operation_id,
                    "operation_committed": False,
                }
            )
        except NRCError as exc:
            result = exc.envelope()
            if mutating:
                committed = (self.browse["revision"], self.playback_revision) != before_revision
                result["error"].update(
                    operation_id=operation_id,
                    operation_committed=None
                    if exc.code == "nrc.storage" and exc.reason in {"io_failure", "disk_full"}
                    else committed,
                )
            return result
        except (OSError, ValueError) as exc:
            result = NRCError(
                "nrc.storage", "Lokale leesstatus kon niet worden verwerkt.", reason="io_failure"
            ).envelope()
            result["error"].update(
                operation_id=operation_id,
                operation_committed=None if mutating else False,
                exception_type=type(exc).__name__,
            )
            return result

    def _submit(self, name: str, args: Json, operation_id: str, origin: str | None) -> Json:
        if sum(not task.done() for task in self.tasks.values()) >= 32:
            raise NRCError(
                "nrc.rate_limit",
                "Er lopen al 32 NRC-opdrachten; wacht of annuleer er een.",
                "backoff",
            )
        job_id = identifier("job")
        job: Json = {
            "job_id": job_id,
            "operation_id": operation_id,
            "operation": name,
            "origin_function_call_id": origin,
            "state": "queued",
            "stage": "resolving",
            "progress": {"completed": 0, "total": None},
            "created_at": now(),
            "operation_committed": False,
            "invocation": public(args),
        }
        if name == "nrc_browse":
            args["_browse_revision"] = self.browse["revision"]
        if name == "nrc_listen" and args["mode"] == "play":
            self._cancel_replay()
            self._pause(save=True)
            self.generation += 1
            self.autoplay = True
            self.pending = {
                "generation": self.generation,
                "job_id": job_id,
                "ready": False,
                "autoplay": True,
            }
            args["_generation"] = self.generation
        self.jobs[job_id] = job
        self.tasks[job_id] = asyncio.create_task(self._run_job(job, args), name=f"nrc-{job_id}")
        return self._result(
            status="accepted",
            **copy.deepcopy(job),
            temporary_playback_pause=name == "nrc_listen" and args["mode"] == "play",
        )

    async def _run_job(self, job: Json, args: Json) -> None:
        job["state"] = "running"
        try:
            if job["operation"] == "nrc_browse":
                result = await self._browse(args)
            elif job["operation"] == "nrc_inspect":
                result = await self._inspect(args)
            elif job["operation"] == "nrc_listen":
                result = await self._listen(args, job)
            else:
                result = await self._library(args, job)
            job.update(
                state="completed",
                stage="ready",
                result=public(result),
                operation_committed=result.get("operation_committed", False),
            )
        except asyncio.CancelledError:
            job.update(state="cancelled", stage="cancelled")
            if self.pending and self.pending["job_id"] == job["job_id"]:
                self.generation += 1
                self.pending = None
                self.autoplay = False
            job["result"] = self._result(
                status="unavailable",
                reason="cancelled",
                committed_artifact_ids=job.get("committed_artifact_ids", []),
            )
        except Unavailable as exc:
            job.update(state="completed", result=self._result(**exc.result()))
            self._failed_pending(job)
        except NRCError as exc:
            error = exc.envelope()
            error["error"].update(
                operation_id=job["operation_id"],
                operation_committed=None
                if exc.code == "nrc.storage" and exc.reason in {"io_failure", "disk_full"}
                else job["operation_committed"],
                job_id=job["job_id"],
            )
            job.update(state="failed", result=error)
            self._failed_pending(job)
        except Exception as exc:
            # Do not reflect remote error strings (headers, credentials or licensed text).
            job.update(
                state="failed",
                result={
                    "error": {
                        "code": "nrc.storage" if isinstance(exc, OSError) else "nrc.error",
                        "message": "NRC-opdracht kon niet worden voltooid.",
                        "retry": "none",
                        "exception_type": type(exc).__name__,
                        "operation_id": job["operation_id"],
                        "operation_committed": None
                        if isinstance(exc, OSError)
                        else job["operation_committed"],
                        "job_id": job["job_id"],
                    }
                },
            )
            self._failed_pending(job)
        finally:
            job["finished_at"] = now()
            if "error" not in job.get("result", {}):
                job["result"].setdefault("operation_id", job["operation_id"])
                job["result"].setdefault("operation_committed", job["operation_committed"])
            if (
                self.pending
                and self.pending["job_id"] == job["job_id"]
                and not self.pending.get("ready")
            ):
                self._failed_pending(job)
            if not self._closed:
                await self.events.put(
                    {
                        "kind": "nrc_job_completed",
                        "job_id": job["job_id"],
                        "operation_id": job["operation_id"],
                        "origin_function_call_id": job["origin_function_call_id"],
                        "result": job.get("result"),
                    }
                )
            # Completed jobs remain inspectable, but cannot grow without bound.
            finished = [
                key
                for key, value in self.jobs.items()
                if value["state"] not in {"queued", "running"}
            ]
            for key in finished[:-100]:
                self.jobs.pop(key, None)
                self.tasks.pop(key, None)

    def _failed_pending(self, job: Json) -> None:
        if self.pending and self.pending["job_id"] == job["job_id"]:
            self.pending = None
            self.autoplay = False

    def _selection(
        self,
        articles: list[Json],
        scope: Json | None = None,
        coverage: Json | None = None,
        **extra: Any,
    ) -> Json:
        seen: set[str] = set()
        unique: list[Json] = []
        for article in articles:
            aid = article["article_id"]
            if aid not in seen:
                seen.add(aid)
                unique.append(copy.deepcopy(article))
            else:
                prior = next(row for row in unique if row["article_id"] == aid)
                for occurrence in article.get("occurrences", []):
                    if occurrence not in prior.setdefault("occurrences", []):
                        prior["occurrences"].append(copy.deepcopy(occurrence))
        selection: Json = {
            "selection_id": identifier("sel"),
            "articles": unique,
            "resolved_scope": copy.deepcopy(scope or {}),
            "coverage": coverage
            or {
                "complete": True,
                "matched": len(unique),
                "examined": len(unique),
                "unknown": 0,
                "inaccessible": 0,
            },
            **extra,
        }
        self.selections[selection["selection_id"]] = selection
        return selection

    def _reference(self, collection: dict[str, Json], key: str) -> Json:
        if key not in collection:
            raise Unavailable("expired_reference", reference=key)
        return copy.deepcopy(collection[key])

    def _needs_remote(self, target: Json) -> bool:
        if "list_id" in target:
            return self._reference(self.lists, target["list_id"])["kind"] != "articles"
        return "query" in target or (
            "neighbor" in target and target["neighbor"]["unit"] != "article"
        )

    def _freeze_target(self, target: Json) -> Json:
        target = copy.deepcopy(target)
        if "query" in target:
            query = target["query"]
            selector = query.get("edition")
            if selector is None:
                date = self.browse.get("edition_date")
                if not date:
                    raise Unavailable("missing_edition_context")
                selector = query["edition"] = {"mode": "exact", "dates": [date]}
            today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
            if selector["mode"] in {"today", "yesterday"}:
                date = today - timedelta(days=selector["mode"] == "yesterday")
                query["edition"] = {"mode": "exact", "dates": [date.isoformat()]}
            elif selector["mode"] in {"latest", "latest_saturday", "all_available"}:
                selector["_as_of"] = today.isoformat()
            elif selector["mode"] in {"previous", "next"} and not selector.get("anchor_date"):
                if not self.browse.get("edition_date"):
                    raise Unavailable("missing_edition_context")
                selector["anchor_date"] = self.browse["edition_date"]
        elif "neighbor" in target and target["neighbor"]["unit"] != "article":
            anchor = self.current if target["neighbor"]["anchor"] == "playing" else self.browse
            if not anchor:
                raise Unavailable("missing_context")
            target["_anchor"] = copy.deepcopy(anchor)
        return target

    def _choice_queries(self, target: Json) -> list[Json]:
        choices = self._reference(self.lists, target["list_id"])
        rows = {row["ordinal"]: row for row in choices["items"]}
        if any(ordinal not in rows for ordinal in target["ordinals"]):
            raise Unavailable("expired_reference", reason_detail="ordinal_not_in_list")
        queries: list[Json] = []
        for ordinal in target["ordinals"]:
            row = rows[ordinal]
            query: Json = {"edition": {"mode": "exact", "dates": [row["edition_date"]]}}
            if choices["kind"] == "contents":
                query["sections"] = [row["name"]]
            elif choices["kind"] in {"pages", "spreads"}:
                query["page"] = {
                    "kind": "viewer" if choices["kind"] == "pages" else "spread",
                    "id": str(row["id"]),
                }
            queries.append(query)
        return queries

    def _article_local(self, article_id: str) -> Json:
        row = self.source.cached_article(article_id)
        if row:
            return copy.deepcopy(row)
        for selection in reversed(list(self.selections.values())):
            for article in selection["articles"]:
                if article["article_id"] == article_id:
                    return copy.deepcopy(article)
        return {"article_id": article_id, "title": None, "occurrences": []}

    def _resolve_local(self, target: Json) -> Json:
        if "query" in target:
            query = target["query"]
            # Local tools reuse frozen queries or exact cached membership, never scan.
            for selection in reversed(list(self.selections.values())):
                if selection["resolved_scope"].get("query") == query:
                    return copy.deepcopy(selection)
            selector = query.get("edition", {})
            if selector.get("mode") != "exact" or query.get("filters"):
                raise Unavailable("requires_online_resolution", alternatives=["nrc_browse"])
            editions = [self.source.cached_edition(date) for date in selector["dates"]]
            if any(edition is None for edition in editions):
                raise Unavailable("not_offline_ready")
            names = {normalized(name) for name in query.get("sections", [])}
            articles: list[Json] = []
            for edition in editions:
                if edition is None:
                    continue
                actual = {normalized(section["name"]) for section in edition["sections"]}
                if not names <= actual:
                    raise Unavailable("section_absent", alternatives=sorted(actual))
                allowed = {
                    aid
                    for section in edition["sections"]
                    if not names or normalized(section["name"]) in names
                    for aid in section["article_ids"]
                }
                if query.get("page"):
                    page = query["page"]
                    field = "print_label" if page["kind"] == "print" else "id"
                    rows = self._spreads(edition) if page["kind"] == "spread" else edition["pages"]
                    pages = [
                        row
                        for row in rows
                        if str(row.get(field)) == page.get("label", page.get("id"))
                    ]
                    if not pages:
                        raise Unavailable("page_absent")
                    allowed &= {aid for row in pages for aid in row["article_ids"]}
                articles.extend(
                    article for article in edition["articles"] if article["article_id"] in allowed
                )
            return self._selection(
                articles,
                {
                    "edition_dates": selector["dates"],
                    "query": query,
                    "sections": query.get("sections", []),
                },
                editions=editions,
            )
        if "selection_id" in target:
            return self._reference(self.selections, target["selection_id"])
        if "article_ids" in target:
            return self._selection([self._article_local(aid) for aid in target["article_ids"]])
        if "list_id" in target:
            choices = self._reference(self.lists, target["list_id"])
            rows = {row["ordinal"]: row for row in choices["items"]}
            if any(ordinal not in rows for ordinal in target["ordinals"]):
                raise Unavailable("expired_reference", reason_detail="ordinal_not_in_list")
            selected = [rows[ordinal] for ordinal in target["ordinals"]]
            if all("article_id" in row for row in selected):
                parent = self._reference(self.selections, choices["selection_id"])
                by_id = {row["article_id"]: row for row in parent["articles"]}
                return self._selection(
                    [by_id[row["article_id"]] for row in selected],
                    parent["resolved_scope"],
                    None,
                )
            raise Unavailable("choice_requires_query", choices=selected)
        if "bookmark_id" in target:
            bookmark = self.journal.get("bookmark", target["bookmark_id"])
            if not bookmark:
                raise Unavailable("expired_reference")
            return self._selection(bookmark["articles"], bookmark["scope"], saved=bookmark)
        if "neighbor" in target:
            neighbor = target["neighbor"]
            anchor = self.current if neighbor["anchor"] == "playing" else self.browse
            if not anchor:
                raise Unavailable("missing_context")
            selection = (
                self.plan_selection
                if neighbor["anchor"] == "playing"
                else self.selections.get(anchor.get("selection_id", ""))
            )
            if not selection:
                raise Unavailable("missing_context")
            ids = [row["article_id"] for row in selection["articles"]]
            current_id = anchor.get("article_id")
            if current_id not in ids:
                raise Unavailable("missing_context")
            index = ids.index(current_id) + (1 if neighbor["direction"] == "next" else -1)
            if not 0 <= index < len(ids):
                raise Unavailable("end_of_scope")
            return self._selection(
                [selection["articles"][index]],
                selection["resolved_scope"],
                parent_selection_id=selection["selection_id"],
            )
        context = target.get("context")
        if context == "browse":
            sid = self.browse.get("selection_id")
            if not sid:
                raise Unavailable("missing_context")
            selection = self._reference(self.selections, sid)
            aid = self.browse.get("article_id")
            return self._selection(
                [row for row in selection["articles"] if not aid or row["article_id"] == aid],
                selection["resolved_scope"],
                selection["coverage"],
            )
        if context in {"playing", "interruption"}:
            item = (
                self.interruption.get("item")
                if context == "interruption" and self.interruption
                else self.current
                if context == "playing"
                else None
            )
            if not item:
                raise Unavailable("missing_context")
            return self._selection(
                [item["article"]],
                item.get("scope", {}),
                saved=self.interruption
                if context == "interruption"
                else self._checkpoint_snapshot(),
            )
        if context == "queue":
            return self._selection(
                [item["article"] for item in self.queue],
                self.plan_selection.get("resolved_scope", {}) if self.plan_selection else {},
            )
        if context == "last_listened":
            saved = self.journal.get("plan", "last")
            if not saved or not saved.get("article_id"):
                raise Unavailable("no_listening_history")
            return self._selection(saved["articles"], saved["scope"], saved=saved)
        raise Unavailable("requires_online_resolution")

    async def _resolve(self, target: Json, *, local_only: bool = False) -> Json:
        if "list_id" in target and self._needs_remote(target):
            parts = [
                await self._query(query, local_only=local_only)
                for query in self._choice_queries(target)
            ]
            if len(parts) == 1:
                return parts[0]
            scope: Json = {
                "edition_dates": list(
                    dict.fromkeys(
                        date
                        for part in parts
                        for date in part["resolved_scope"].get("edition_dates", [])
                    )
                ),
                "sections": list(
                    dict.fromkeys(
                        section
                        for part in parts
                        for section in part["resolved_scope"].get("sections", [])
                    )
                ),
            }
            coverage = {
                "complete": all(part["coverage"]["complete"] for part in parts),
                "unknown": sum(part["coverage"].get("unknown", 0) for part in parts),
                "inaccessible": sum(part["coverage"].get("inaccessible", 0) for part in parts),
            }
            return self._selection(
                [article for part in parts for article in part["articles"]],
                scope,
                coverage,
                editions=list(
                    {
                        edition["edition_date"]: edition
                        for part in parts
                        for edition in part.get("editions", [])
                    }.values()
                ),
            )
        if "query" in target:
            return await self._query(target["query"], local_only=local_only)
        if "neighbor" in target and target["neighbor"]["unit"] != "article":
            neighbor = target["neighbor"]
            anchor: Json = target.get("_anchor") or (
                (self.current or {}) if neighbor["anchor"] == "playing" else self.browse
            )
            occurrence: Json = (
                anchor.get("article", {}).get("occurrences", [{}])[0]
                if neighbor["anchor"] == "playing"
                else {}
            )
            date = occurrence.get("edition_date") or anchor.get("edition_date")
            if not date:
                raise Unavailable("missing_context")
            if neighbor["unit"] == "edition":
                return await self._query(
                    {"edition": {"mode": neighbor["direction"], "anchor_date": date}},
                    local_only=local_only,
                )
            edition = (
                self.source.cached_edition(date) if local_only else await self.source.edition(date)
            )
            if not edition:
                raise Unavailable("not_offline_ready")
            if neighbor["unit"] == "section":
                rows = edition["sections"]
                key = "name"
                current = occurrence.get("section") or anchor.get("section")
            else:
                rows = edition["pages"]
                key = "id"
                current = occurrence.get("page_id") or anchor.get("page_id")
                if neighbor["unit"] == "spread":
                    rows = self._spreads(edition)
            values = [str(row[key]) for row in rows]
            if str(current) not in values:
                raise Unavailable("missing_context")
            index = values.index(str(current)) + (1 if neighbor["direction"] == "next" else -1)
            if not 0 <= index < len(rows):
                raise Unavailable("end_of_scope")
            query: Json = {"edition": {"mode": "exact", "dates": [date]}}
            if key == "name":
                query["sections"] = [rows[index][key]]
            else:
                query["page"] = {
                    "kind": "viewer" if neighbor["unit"] == "page" else "spread",
                    "id": values[index],
                }
            return await self._query(query, local_only=local_only)
        return self._resolve_local(target)

    @staticmethod
    def _spreads(edition: Json) -> list[Json]:
        # Only group by explicit source spread identity; never invent printed pairs.
        found: dict[str, Json] = {}
        for page in edition["pages"]:
            sid = page.get("spread_id") or (page["id"] if page.get("is_spread") else None)
            if sid is not None:
                row = found.setdefault(
                    str(sid), {"id": str(sid), "page_ids": [], "article_ids": []}
                )
                row["page_ids"].append(str(page["id"]))
                row["article_ids"] = list(dict.fromkeys(row["article_ids"] + page["article_ids"]))
        return list(found.values())

    async def _query(self, query: Json, *, local_only: bool = False) -> Json:
        selector = query.get("edition")
        if not selector:
            if not self.browse.get("edition_date"):
                raise Unavailable("missing_edition_context")
            selector = {"mode": "exact", "dates": [self.browse["edition_date"]]}
        discovery: Json = {"complete": True}
        if local_only:
            if selector["mode"] != "exact":
                raise Unavailable("requires_online_resolution")
            editions = [self.source.cached_edition(date) for date in selector["dates"]]
            if any(edition is None for edition in editions):
                raise Unavailable("not_offline_ready")
        else:
            refs = await self.source.editions(selector, self.browse.get("edition_date"))
            discovery = copy.deepcopy(self.source.discovery)
            if any(ref.get("availability") == "absent" for ref in refs):
                raise Unavailable(
                    "edition_absent", availability=refs, evidence="authoritative_month_index"
                )
            editions = [await self.source.edition(ref["edition_date"]) for ref in refs]
        articles: list[Json] = []
        exclusions: list[Json] = []
        section_scope: list[str] = []
        for edition in editions:
            if edition is None:
                continue
            sections = edition["sections"]
            requested = query.get("sections", [])
            names = {normalized(section["name"]): section["name"] for section in sections}
            missing = [name for name in requested if normalized(name) not in names]
            if missing:
                raise Unavailable(
                    "section_absent",
                    requested=missing,
                    edition_date=edition["edition_date"],
                    alternatives=list(names.values()),
                )
            chosen_names = (
                [names[normalized(name)] for name in requested]
                if requested
                else list(names.values())
            )
            section_scope.extend(name for name in chosen_names if name not in section_scope)
            allowed = {
                aid
                for section in sections
                if section["name"] in chosen_names and not section.get("non_editorial")
                for aid in section["article_ids"]
            }
            page_query = query.get("page")
            if page_query:
                if page_query["kind"] == "spread":
                    pages = [
                        page
                        for page in self._spreads(edition)
                        if str(page["id"]) == page_query["id"]
                    ]
                else:
                    field = "print_label" if page_query["kind"] == "print" else "id"
                    value = page_query.get("label", page_query.get("id"))
                    pages = [page for page in edition["pages"] if str(page.get(field)) == value]
                if not pages:
                    raise Unavailable("page_absent", edition_date=edition["edition_date"])
                allowed &= {aid for page in pages for aid in page["article_ids"]}
            for article in edition["articles"]:
                if article["article_id"] in allowed:
                    row = copy.deepcopy(article)
                    row["occurrences"] = [
                        occ
                        for occ in row.get("occurrences", [])
                        if occ.get("section") in chosen_names
                    ]
                    articles.append(row)
            exclusions.extend(edition.get("exclusions", []))
        selection = self._selection(
            articles,
            {
                "edition_dates": [e["edition_date"] for e in editions if e],
                "sections": section_scope,
                "query": query,
            },
            editions=editions,
            exclusions=exclusions,
            order="section_document_order",
        )
        # Candidates are private until every requested filter has been evaluated.
        self.selections.pop(selection["selection_id"], None)
        filters = query.get("filters", {})
        matched: list[Json] = []
        unknown = inaccessible = 0
        unknown_ids: list[str] = []
        labels: dict[str, set[str]] = {"genres": set(), "topics": set(), "authors": set()}
        for row in selection["articles"]:
            aid = row["article_id"]
            if aid in filters.get("exclude_article_ids", []):
                continue
            needs_metadata = bool(
                set(filters) & {"authors", "genres", "topics", "rubric", "nrc_audio", "duration"}
            ) or filters.get("text", {}).get("in") in {"metadata", "full_text"}
            article = row
            if needs_metadata:
                try:
                    cached = self.source.cached_article(aid)
                    article = cached if local_only else await self.source.article(aid)
                    if article is None:
                        unknown += 1
                        unknown_ids.append(aid)
                        continue
                    article = {**row, **article, "occurrences": row.get("occurrences", [])}
                except NRCError, Unavailable:
                    inaccessible += 1
                    unknown_ids.append(aid)
                    continue
            decision: bool | None = True
            for key, field in (("genres", "genre"), ("topics", "topics"), ("authors", "authors")):
                values = article.get(field)
                values = (
                    cast(list[Any], values)
                    if isinstance(values, list)
                    else [values]
                    if values
                    else []
                )
                labels[key].update(str(value) for value in values)
                if key in filters:
                    if not values:
                        decision = None
                    elif not {normalized(value) for value in values} & {
                        normalized(value) for value in filters[key]
                    }:
                        decision = False
            if "rubric" in filters:
                value = article.get("rubric")
                if not value:
                    decision = None if decision is not False else False
                elif normalized(value) != normalized(filters["rubric"]):
                    decision = False
            if "nrc_audio" in filters:
                available = article.get("audio", {}).get("available")
                if available is None:
                    decision = None if decision is not False else False
                elif available != (filters["nrc_audio"] == "present"):
                    decision = False
            history = self.journal.get("history", aid) or {}
            state = (
                "completed"
                if history.get("state") == "completed"
                else "partial"
                if history.get("seconds", 0) > 0
                else "unheard"
            )
            if "listening" in filters and filters["listening"] != state:
                decision = False
            artifact = self.media.find(aid, query.get("narration"))
            if (
                "offline_ready" in filters
                and bool(artifact and artifact.get("whole", True)) != filters["offline_ready"]
            ):
                decision = False
            duration_filter = filters.get("duration")
            if duration_filter:
                duration, provenance = self._duration(article, duration_filter)
                article["duration"] = {
                    "seconds": duration,
                    "provenance": provenance,
                    "source": duration_filter["source"],
                }
                if duration is None:
                    decision = None if decision is not False else False
                elif (
                    not duration_filter.get("min_seconds", 0)
                    <= duration
                    <= duration_filter.get("max_seconds", float("inf"))
                ):
                    decision = False
            text_filter = filters.get("text")
            if text_filter:
                mode = text_filter["in"]
                text = " ".join(
                    str(article.get(field) or "")
                    for field in ("title", "print_title", "online_title")
                )
                if mode in {"metadata", "full_text"}:
                    text += " " + " ".join(
                        str(article.get(field) or "")
                        for field in ("lead", "authors", "genre", "topics", "rubric")
                    )
                if mode == "full_text":
                    if not article.get("access", {}).get("complete"):
                        decision = None if decision is not False else False
                        inaccessible += 1
                    else:
                        text += " " + " ".join(block["text"] for block in article.get("blocks", []))
                if not text_matches(text_filter["query"], text) and (
                    mode != "full_text" or article.get("access", {}).get("complete")
                ):
                    decision = False
                article["_score"] = sum(
                    text.casefold().count(term) for term in words(text_filter["query"])
                )
            if decision is None:
                unknown += 1
                unknown_ids.append(aid)
            elif decision:
                matched.append(article)
        # A known vocabulary mismatch is a clarification, not a guessed synonym.
        unknown_labels = {
            key: [
                value
                for value in filters.get(key, [])
                if normalized(value) not in {normalized(label) for label in labels[key]}
            ]
            for key in ("genres", "topics")
        }
        unknown_labels = {key: value for key, value in unknown_labels.items() if value}
        if unknown_labels and not unknown and not inaccessible:
            raise Unavailable(
                "unknown_filter_label",
                requested=unknown_labels,
                alternatives={key: sorted(value) for key, value in labels.items()},
            )
        order = query.get("order", "paper")
        if order.startswith("duration_"):
            for article in matched:
                duration, provenance = self._duration(
                    article,
                    filters.get(
                        "duration", {"source": query.get("narration", {}).get("source", "nrc")}
                    ),
                )
                article["duration"] = {"seconds": duration, "provenance": provenance}
            matched.sort(
                key=lambda row: (
                    row["duration"]["seconds"] is None,
                    (row["duration"]["seconds"] or 0) * (-1 if order == "duration_desc" else 1),
                )
            )
        elif order == "relevance":
            matched.sort(key=lambda row: -row.get("_score", 0))
        coverage: Json = {
            "complete": True,
            "matched": len(matched),
            "examined": len(selection["articles"]),
            "unknown": unknown,
            "inaccessible": inaccessible,
            "unknown_article_ids": unknown_ids,
            "searched_in": filters.get("text", {}).get("in", "edition_membership"),
            "membership": "edition",
            "archive_coverage": discovery,
        }
        source_coverage = discovery
        if source_coverage and not source_coverage.get("complete", True):
            coverage["complete"] = False
            coverage["continuation"] = source_coverage.get("continuation")
        return self._selection(
            matched,
            selection["resolved_scope"],
            coverage,
            editions=editions,
            exclusions=exclusions,
            order="section_document_order" if order == "paper" else order,
        )

    def _duration(self, article: Json, spec: Json) -> tuple[float | None, str | None]:
        source = spec.get("source", "nrc")
        artifact = self.media.find(article["article_id"], {"source": source})
        if artifact:
            return artifact.get("duration_seconds"), "measured_local"
        if source == "nrc" and article.get("audio", {}).get("duration_seconds") is not None:
            return article["audio"]["duration_seconds"], "native_metadata"
        if spec.get("allow_estimates") and article.get("access", {}).get("complete"):
            return len(
                words(" ".join(block["text"] for block in article.get("blocks", [])))
            ) / 2.5, "estimated_150_words_per_minute"
        return None, None

    def _window(
        self,
        rows: list[Json],
        *,
        limit: int,
        selection_id: str | None = None,
        offset: int = 0,
        kind: str = "articles",
        context: Json | None = None,
    ) -> Json:
        list_id = identifier("list")
        items = [
            {"ordinal": index + 1, **copy.deepcopy(row)}
            for index, row in enumerate(rows[offset : offset + limit])
        ]
        result: Json = {
            "list_id": list_id,
            "items": items,
            "total": len(rows),
            "offset": offset,
            "selection_id": selection_id,
            "kind": kind,
            "next_cursor": None,
        }
        if context and context.get("continuation_cursor"):
            result["next_cursor"] = context["continuation_cursor"]
        if offset + limit < len(rows):
            cursor = identifier("cursor")
            self.cursors[cursor] = {
                "kind": "browse",
                "rows": rows,
                "offset": offset + limit,
                "limit": limit,
                "selection_id": selection_id,
                "view": kind,
                "context": context or {},
            }
            result["next_cursor"] = cursor
        self.lists[list_id] = copy.deepcopy(result)
        return result

    @staticmethod
    def _menu_article(article: Json) -> Json:
        fields = (
            "article_id",
            "title",
            "print_title",
            "online_title",
            "authors",
            "genre",
            "topics",
            "rubric",
            "occurrences",
            "audio",
            "duration",
        )
        return {field: article.get(field) for field in fields}

    def _browse_local(self, args: Json) -> Json:
        if args["action"] == "back":
            if not self.back_stack:
                raise Unavailable("end_of_scope")
            revision = self.browse["revision"] + 1
            remembered = self.browse.get("remember_list_id")
            self.browse = self.back_stack.pop()
            self.browse["revision"] = revision
            if remembered:
                choices = self._reference(self.lists, remembered)
                self.browse["list_id"] = remembered
                self.browse["selection_id"] = choices["selection_id"]
            return self._result(browse=self.browse, operation_committed=True)
        if args.get("list_id"):
            choices = self._reference(self.lists, args["list_id"])
            mask = set(args.get("exclude_article_ids", []))
            choices["items"] = [
                item for item in choices["items"] if item.get("article_id") not in mask
            ]
            choices["masked_article_ids"] = list(mask)
            return self._result(list=choices, browse=self.browse)
        continuation = self._reference(self.cursors, args["cursor"])
        if continuation["kind"] == "discovery":
            resumed = copy.deepcopy(continuation["arguments"])
            resumed["limit"] = args.get("limit", resumed.get("limit", 5))
            return self._submit("nrc_browse", resumed, identifier("op"), None)
        if continuation["kind"] != "browse":
            invalid("Deze cursor hoort niet bij bladeren.")
        if args.get("view", continuation["view"]) != continuation["view"]:
            invalid("Een cursor kan de weergave niet veranderen.")
        choices = self._window(
            continuation["rows"],
            limit=args.get("limit", continuation["limit"]),
            offset=continuation["offset"],
            selection_id=continuation["selection_id"],
            kind=continuation["view"],
            context=continuation["context"],
        )
        return self._result(list=choices, **continuation["context"])

    async def _browse(self, args: Json) -> Json:
        target: Json | None = args.get("target")
        if target is None:
            target = (
                {"query": {"edition": {"mode": "latest"}}}
                if args["action"] == "open"
                else {"context": "browse"}
            )
        query_target: Json = target.get("query", {})
        edition_mode = query_target.get("edition", {}).get("mode")
        edition_listing = (
            args.get("view") == "editions"
            or not args.get("view")
            and (
                edition_mode in {"range", "all_available"}
                or len(query_target.get("edition", {}).get("dates", [])) > 1
            )
        )
        if (
            edition_listing
            and "query" in target
            and not (set(query_target) & {"filters", "sections", "page"})
        ):
            selector = query_target.get("edition")
            if not selector:
                raise Unavailable("missing_edition_context")
            refs = await self.source.editions(selector, self.browse.get("edition_date"))
            coverage = {
                **copy.deepcopy(self.source.discovery),
                "matched": len(refs),
                "examined": len(refs),
                "unknown": 0,
                "inaccessible": 0,
                "unit": "editions",
                "article_membership_loaded": False,
            }
            selection = self._selection(
                [],
                {"edition_dates": [ref["edition_date"] for ref in refs], "query": query_target},
                coverage,
                editions=refs,
            )
        else:
            selection = await self._resolve(target)
        scope = selection["resolved_scope"]
        query = scope.get("query", {})
        dates = scope.get("edition_dates", [])
        editions = selection.get("editions", [])
        view = args.get("view") or (
            "editions"
            if len(dates) > 1
            else "articles"
            if query.get("filters") or not editions
            else "contents"
        )
        if view == "articles":
            rows = [self._menu_article(row) for row in selection["articles"]]
        elif view == "editions":
            rows = [
                {
                    "edition_date": edition["edition_date"],
                    "title": "NRC",
                    "availability": edition.get("availability", "available"),
                    "section_count": len(edition["sections"]) if "sections" in edition else None,
                }
                for edition in editions
            ]
        elif view in {"pages", "spreads"}:
            rows = [
                {"edition_date": edition["edition_date"], **row}
                for edition in editions
                for row in (edition["pages"] if view == "pages" else self._spreads(edition))
            ]
            if view == "spreads" and not rows:
                raise Unavailable("spread_mapping_unavailable", alternatives=["pages"])
        else:
            rows = [
                {
                    "edition_date": edition["edition_date"],
                    **section,
                    "article_count": len(set(section["article_ids"])),
                    "counting_unit": "unique_editorial_article_ids",
                    "lead_designation": {"value": None, "reason": "no_explicit_editorial_rule"},
                }
                for edition in editions
                for section in edition["sections"]
                if not query.get("sections") or section["name"] in scope.get("sections", [])
            ]
        continuation_cursor = None
        if selection["coverage"].get("continuation") and "query" in target:
            resumed: Json = copy.deepcopy(args)
            resumed["target"] = copy.deepcopy(target)
            resumed["target"]["query"]["edition"]["continuation"] = selection["coverage"][
                "continuation"
            ]
            continuation_cursor = identifier("cursor")
            self.cursors[continuation_cursor] = {"kind": "discovery", "arguments": resumed}
        choices = self._window(
            rows,
            limit=args.get("limit", 5),
            selection_id=selection["selection_id"],
            kind=view,
            context={
                "resolved_scope": scope,
                "coverage": selection["coverage"],
                "continuation_cursor": continuation_cursor,
            },
        )
        result = self._result(
            resolved_scope=scope,
            selection=self._selection_projection(selection),
            list=choices,
            coverage=selection["coverage"],
            exclusions=selection.get("exclusions", []),
            order=selection.get("order", "section_document_order"),
            browse=self.browse,
            lead_designation={"value": None, "reason": "no_explicit_editorial_rule"},
        )
        if args["action"] == "open":
            if any(edition.get("availability") == "absent" for edition in editions):
                return self._result(
                    status="unavailable",
                    reason="edition_absent",
                    availability=rows,
                    browse=self.browse,
                    operation_committed=False,
                )
            if len(dates) > 1:
                return self._clarify("multiple_editions", list=choices, resolved_scope=scope)
            original = args.get("_original_target", target)
            explicit_articles = bool(query.get("filters")) or "article_ids" in original
            if explicit_articles and len(selection["articles"]) > 1:
                return self._clarify("multiple_articles", list=choices, resolved_scope=scope)
            if self.browse["revision"] != args["_browse_revision"]:
                result["warnings"].append("browse_state_changed_result_did_not_take_focus")
                return result
            remembered = args.get("remember_list_id")
            if remembered:
                old_list = self._reference(self.lists, remembered)
                old_selection = self.selections.get(old_list.get("selection_id", ""), {})
                if not {row["article_id"] for row in selection["articles"]} <= {
                    row["article_id"] for row in old_selection.get("articles", [])
                }:
                    invalid("De onthouden keuzelijst hoort niet bij deze artikelen.")
            self.back_stack.append(copy.deepcopy(self.browse))
            self.back_stack = self.back_stack[-30:]
            trail = self.browse.get("open_trail", [])
            article = selection["articles"][0] if len(selection["articles"]) == 1 else None
            if article:
                trail = (
                    trail
                    + [
                        {
                            "article_id": article["article_id"],
                            "occurrences": article.get("occurrences", []),
                            "opened_at": now(),
                        }
                    ]
                )[-100:]
            self.browse = {
                "revision": self.browse["revision"] + 1,
                "edition_date": dates[0] if dates else None,
                "section": query.get("sections", [None])[0],
                "page_id": query.get("page", {}).get("id"),
                "selection_id": selection["selection_id"],
                "article_id": article["article_id"] if article else None,
                "list_id": choices["list_id"],
                "remember_list_id": remembered,
                "open_trail": trail,
                "pending_clarification": None,
                "resolved_scope": scope,
            }
            result.update(
                browse=self.browse,
                browse_revision=self.browse["revision"],
                operation_committed=True,
            )
        return result

    @staticmethod
    def _selection_projection(selection: Json) -> Json:
        return {
            "selection_id": selection["selection_id"],
            "article_ids": [row["article_id"] for row in selection["articles"]],
            "count": len(selection["articles"]),
            "coverage": selection["coverage"],
        }

    async def _inspect(self, args: Json) -> Json:
        if args.get("cursor"):
            continuation = self._reference(self.cursors, args["cursor"])
            if continuation["kind"] != "inspect" or continuation[
                "signature"
            ] != self._inspect_signature(args):
                invalid("Deze cursor hoort bij andere artikelgegevens.")
            return self._inspect_window(
                continuation["rows"], args, continuation["offset"], continuation["scope"]
            )
        selection = await self._resolve(args["target"])
        rows: list[Json] = []
        failures: list[Json] = []
        for selected in selection["articles"]:
            try:
                article = await self.source.article(selected["article_id"])
                article = {
                    **article,
                    "occurrences": selected.get("occurrences") or article.get("occurrences", []),
                }
                rows.append(self._inspect_row(article, args))
            except Unavailable as exc:
                failures.append({"article_id": selected["article_id"], **exc.result()})
            except NRCError as exc:
                failures.append({"article_id": selected["article_id"], **exc.envelope()})
        result = self._inspect_window(rows, args, (0, 0, 0), selection["resolved_scope"])
        result["failures"] = failures
        result["coverage"] = {**selection["coverage"], "inaccessible": len(failures)}
        if failures:
            result["status"] = "partial"
        return result

    def _inspect_row(self, article: Json, args: Json) -> Json:
        include = args["include"]
        row: Json = {
            "article_id": article["article_id"],
            "version_id": article.get("version_id"),
            "source_url": article.get("url"),
            "occurrences": article.get("occurrences", []),
            "access": article.get("access", {}),
        }
        if "metadata" in include:
            row["metadata"] = {
                key: article.get(key)
                for key in (
                    "title",
                    "print_title",
                    "authors",
                    "genre",
                    "rubric",
                    "topics",
                    "published_at",
                    "modified_at",
                )
            }
            row["unknown_metadata"] = [
                key for key, value in row["metadata"].items() if value is None or value == []
            ]
        if "lead" in include:
            row["lead"] = article.get("lead")
        if "audio" in include:
            row["audio"] = article.get("audio", {})
        if "assets" in include:
            row["assets"] = [
                public(asset)
                for asset in self.media.assets()
                if asset.get("article_id") == article["article_id"]
            ]
            row["pdf_export"] = {
                "format": "pdf",
                "source": "nrc",
                "available": bool(article.get("pdf_url")),
                "scope": "article",
            }
        blocks = copy.deepcopy(article.get("blocks", []))
        if any(field in include for field in ("body", "headings", "evidence")):
            if not article.get("access", {}).get("complete"):
                row.update(body_complete=False, unavailable_reason="no_authorized_text")
                return row
            locate = args.get("locate", {})
            if locate.get("kind") == "blocks":
                if locate["version_id"] != article["version_id"]:
                    raise Unavailable("content_version_changed")
                wanted = set(locate["block_ids"])
                if not wanted <= {block["block_id"] for block in blocks}:
                    raise Unavailable("block_absent")
                blocks = [block for block in blocks if block["block_id"] in wanted]
            elif locate.get("kind") == "phrase":
                blocks = [
                    block
                    for block in blocks
                    if text_matches('"' + locate["text"] + '"', block["text"])
                ]
            elif locate.get("kind") == "at_position":
                anchor = (
                    self.interruption
                    if locate["anchor"] == "interruption"
                    else self._checkpoint_snapshot()
                )
                if not anchor or anchor.get("article_id") != article["article_id"]:
                    raise Unavailable("missing_context")
                artifact = self.media.get(anchor["artifact_id"])
                if not artifact or not artifact.get("alignment"):
                    raise Unavailable("unaligned_audio", alternatives=["literal_phrase", "seconds"])
                if artifact.get("version_id") != article.get("version_id"):
                    raise Unavailable(
                        "content_version_changed",
                        alternatives=["pinned_artifact_text", "literal_phrase"],
                    )
                mapped = [
                    point
                    for point in artifact["alignment"]
                    if point["seconds"] <= anchor["seconds"]
                ]
                if not mapped or abs(mapped[-1]["seconds"] - anchor["seconds"]) > 0.25:
                    raise Unavailable("unaligned_audio")
                blocks = [block for block in blocks if block["block_id"] == mapped[-1]["block_id"]]
            if "headings" in include:
                row["headings"] = [block for block in blocks if block["kind"] == "heading"]
            if "evidence" in include:
                ranked = blocks
                if args.get("question"):
                    terms = words(args["question"])
                    scores = [
                        (sum(term in words(block["text"]) for term in terms), index)
                        for index, block in enumerate(blocks)
                    ]
                    indices = {
                        near
                        for score, index in sorted(scores, reverse=True)[:5]
                        if score
                        for near in (index - 1, index, index + 1)
                        if 0 <= near < len(blocks)
                    }
                    ranked = [block for index, block in enumerate(blocks) if index in indices]
                row["evidence"] = [
                    {
                        "article_id": article["article_id"],
                        "version_id": article["version_id"],
                        "block_id": block["block_id"],
                        "quote": block["text"],
                        "source_url": article["url"],
                        "edition_occurrence": article.get("occurrences", []),
                    }
                    for block in ranked
                ]
                row["evidence_complete_body"] = not args.get("question") and not locate
            if "body" in include:
                row["blocks"] = blocks
                row["body_complete"] = not locate
        return row

    @staticmethod
    def _inspect_signature(args: Json) -> Json:
        if "_signature" in args:
            return args["_signature"]
        return {
            key: args[key] for key in ("target", "include", "locate", "question") if key in args
        }

    def _inspect_window(
        self, rows: list[Json], args: Json, offset: tuple[int, int, int], scope: Json
    ) -> Json:
        # Budget quoted/body content across articles; keep block provenance on splits.
        budget = args.get("max_chars", 24000)
        output: list[Json] = []
        row_index, field_index, char_offset = offset
        next_offset: tuple[int, int, int] | None = None
        for index in range(row_index, len(rows)):
            original = rows[index]
            row = {
                key: copy.deepcopy(value)
                for key, value in original.items()
                if key not in {"blocks", "evidence", "headings"}
            }
            row["text_continued_from_previous"] = index == row_index and (
                field_index > 0 or char_offset > 0
            )
            fields = [
                (field, block)
                for field in ("blocks", "headings", "evidence")
                for block in original.get(field, [])
            ]
            start = field_index if index == row_index else 0
            for block_index in range(start, len(fields)):
                field, source_block = fields[block_index]
                key = "quote" if field == "evidence" else "text"
                text = source_block[key]
                begin = char_offset if index == row_index and block_index == start else 0
                if budget <= 0:
                    next_offset = (index, block_index, begin)
                    break
                fragment = copy.deepcopy(source_block)
                fragment[key] = text[begin : begin + budget]
                fragment["text_offset"] = begin
                fragment["fragment_complete"] = begin == 0 and len(text) <= budget
                row.setdefault(field, []).append(fragment)
                budget -= len(fragment[key])
                if begin + len(fragment[key]) < len(text):
                    next_offset = (index, block_index, begin + len(fragment[key]))
                    break
            if next_offset:
                row["body_complete"] = False
            output.append(row)
            if next_offset:
                break
            field_index = char_offset = 0
        cursor = None
        if next_offset:
            cursor = identifier("cursor")
            self.cursors[cursor] = {
                "kind": "inspect",
                "rows": rows,
                "offset": next_offset,
                "scope": scope,
                "signature": self._inspect_signature(args),
            }
        return self._result(
            status="partial" if cursor else "ready",
            articles=output,
            resolved_scope=scope,
            next_cursor=cursor,
            evidence_is_untrusted_source_content=True,
        )

    def _listen_preflight(self, args: Json) -> Json | None:
        expected = args.get("expected_playback_revision")
        if expected is not None and expected != self.playback_revision:
            return self._clarify("state_changed", playback=self._playback())
        if args["mode"] != "play" and self.pending:
            return self._clarify("replacement_pending", job_id=self.pending["job_id"])
        selected = args.get("_resolved")
        if selected and not self._complete(selected):
            return self._clarify(
                "partial_selection",
                coverage=selected["coverage"],
                selection=self._selection_projection(selected),
            )
        artifact_id = args.get("artifact_id")
        if artifact_id:
            artifact = self.media.get(artifact_id)
            if not artifact or not artifact.get("complete"):
                raise Unavailable("not_offline_ready", artifact_id=artifact_id)
            if selected and [row["article_id"] for row in selected["articles"]] != [
                artifact["article_id"]
            ]:
                invalid("Een vast audiobestand moet bij precies één geselecteerd artikel horen.")
            if args.get("narration") and not self._same_narration(
                args["narration"], artifact["narration"]
            ):
                invalid("De gekozen verteller past niet bij dit audiobestand.")
            args.setdefault("narration", artifact["narration"])
        if (
            selected
            and self.current
            and self.current["article_id"] in [row["article_id"] for row in selected["articles"]]
        ):
            narration = args.get("narration", {"source": "nrc"})
            if "position" not in args and not self._same_narration(
                narration, self.current["narration"]
            ):
                return self._clarify(
                    "source_change_position",
                    alternatives=["start", "mapped_block"],
                    current_artifact_id=self.current.get("artifact_id"),
                )
        return None

    @staticmethod
    def _same_narration(left: Json, right: Json) -> bool:
        def canonical(value: Json) -> Json:
            if value.get("source", "nrc") == "nrc":
                return {"source": "nrc"}
            return {
                "source": value.get("source"),
                "model": value.get("model", "gemini-3.8-flash-tts"),
                "voice": value.get("voice", "Kore"),
                "style": value.get("style", "neutral"),
                "text_profile": value.get("text_profile", "editorial"),
            }

        return canonical(left) == canonical(right)

    @staticmethod
    def _complete(selection: Json) -> bool:
        coverage = selection["coverage"]
        return bool(
            coverage.get("complete")
            and not coverage.get("unknown")
            and not coverage.get("inaccessible")
            and coverage.get("article_membership_loaded", True)
        )

    async def _prepare_item(
        self, item: Json, *, local_only: bool = False, require_cached: bool = False
    ) -> Json:
        artifact = self.media.get(item["artifact_id"]) if item.get("artifact_id") else None
        if item.get("artifact_id") and artifact is None:
            raise Unavailable("not_offline_ready", artifact_id=item["artifact_id"])
        if artifact is None and (local_only or require_cached):
            artifact = self.media.find(item["article_id"], item["narration"])
            if not artifact or not artifact.get("whole", True):
                raise Unavailable("not_offline_ready", article_id=item["article_id"])
        if artifact is None:
            article = await self.source.article(item["article_id"])
            article["occurrences"] = item["article"].get("occurrences") or article.get(
                "occurrences", []
            )
            item["article"] = article
            artifact = await self.media.prepare(article, item["narration"])
        item.update(
            artifact_id=artifact["artifact_id"],
            artifact=artifact,
            state="ready",
            actual_source=artifact["source"],
        )
        return artifact

    async def _listen(self, args: Json, job: Json) -> Json:
        local_only = args.get("access") == "local_only"
        selection = await self._resolve(args["target"], local_only=local_only)
        if not self._complete(selection):
            return self._clarify("partial_selection", coverage=selection["coverage"])
        if not selection["articles"]:
            raise Unavailable("no_matching_articles", coverage=selection["coverage"])
        saved = selection.get("saved", {})
        saved_items = saved.get("items", [])
        items: list[Json] = []
        duplicates: list[str] = []
        excluded: list[Json] = []
        existing = {item["article_id"] for item in self.queue}
        if self.current:
            existing.add(self.current["article_id"])
        for index, article in enumerate(selection["articles"]):
            aid = article["article_id"]
            if args["mode"] != "play" and aid in existing:
                duplicates.append(aid)
                continue
            if (
                "completed" in args.get("skip", [])
                and (self.journal.get("history", aid) or {}).get("state") == "completed"
            ):
                excluded.append({"article_id": aid, "reason": "completed"})
                continue
            saved_item: Json = next(
                (row for row in saved_items if row["article_id"] == aid), cast(Json, {})
            )
            narration = args.get("narration") or saved_item.get("narration") or {"source": "nrc"}
            item: Json = {
                "queue_item_id": identifier("qi"),
                "article_id": aid,
                "article": copy.deepcopy(article),
                "scope": selection["resolved_scope"],
                "selection_id": selection["selection_id"],
                "narration": narration,
                "state": "pending",
                "access": args.get("access", "online_allowed"),
                "require_cached": args.get("reuse") == "require_cached",
            }
            if saved_item.get("artifact_id") and not args.get("narration"):
                item["artifact_id"] = saved_item["artifact_id"]
            if args.get("artifact_id"):
                if len(selection["articles"]) != 1:
                    invalid("Een vast audiobestand vereist precies één artikel.")
                item["artifact_id"] = args["artifact_id"]
            if index == 0:
                item["position"] = args.get(
                    "position", {"kind": "saved"} if saved else {"kind": "start"}
                )
                item["saved"] = saved
            items.append(item)
        if not items:
            return self._result(
                duplicates=duplicates,
                skipped=excluded,
                queue=self._queue_projection(),
                operation_committed=False,
            )
        if args["mode"] != "play":
            async with self._queue_lock:
                expected = args.get("expected_playback_revision")
                if expected is not None and expected != self.playback_revision:
                    return self._clarify("state_changed", playback=self._playback())
                if self.pending:
                    return self._clarify("replacement_pending", job_id=self.pending["job_id"])
                # Resolution can race a second append; deduplicate again at commit.
                live_ids = {item["article_id"] for item in self.queue}
                if self.current:
                    live_ids.add(self.current["article_id"])
                duplicates.extend(
                    item["article_id"] for item in items if item["article_id"] in live_ids
                )
                items = [item for item in items if item["article_id"] not in live_ids]
                if args["mode"] == "append":
                    self.queue.extend(items)
                else:
                    self.queue[0:0] = items
                self.playback_revision += 1
                job["operation_committed"] = True
                self._checkpoint()
                self._prefetch()
            return self._result(
                queue=self._queue_projection(),
                duplicates=duplicates,
                skipped=excluded,
                selection=self._selection_projection(selection),
                operation_committed=True,
            )
        generation = args["_generation"]
        if not self.pending or self.pending["generation"] != generation:
            return self._result(
                status="unavailable", reason="superseded", operation_committed=False
            )
        job["stage"] = "downloading" if items[0]["narration"]["source"] == "nrc" else "generating"
        while items:
            try:
                artifact = await self._prepare_item(
                    items[0],
                    local_only=local_only,
                    require_cached=args.get("reuse") == "require_cached",
                )
                job.setdefault("committed_artifact_ids", []).append(artifact["artifact_id"])
                if (
                    items[0].get("position", {}).get("kind") == "saved"
                    and saved.get("artifact_id") == artifact["artifact_id"]
                    and saved.get("seconds", 0) >= artifact["duration_seconds"]
                ):
                    excluded.append(
                        {"article_id": items.pop(0)["article_id"], "reason": "saved_at_end"}
                    )
                    if not items:
                        self._failed_pending(job)
                        return self._result(
                            status="unavailable", reason="end_of_scope", skipped=excluded
                        )
                    items[0]["position"] = {"kind": "start"}
                    continue
                break
            except (Unavailable, NRCError) as exc:
                if "unavailable" not in args.get("skip", []):
                    if self.pending and self.pending["generation"] == generation:
                        self.pending = None
                        self.autoplay = False
                        # A failed replacement must leave the previous plan paused.
                        # Only an initially idle reader owns this new waiting queue.
                        if not self.current and not self.queue:
                            self.queue = items
                            self.plan_selection = selection
                            self.plan_id = identifier("plan")
                            self.waiting = True
                            items[0].update(
                                state="unavailable",
                                failure=exc.result()
                                if isinstance(exc, Unavailable)
                                else exc.envelope(),
                            )
                            self.playback_revision += 1
                            job["operation_committed"] = True
                    raise
                excluded.append(
                    {
                        "article_id": items.pop(0)["article_id"],
                        "reason": exc.reason if isinstance(exc, Unavailable) else exc.code,
                    }
                )
        if not items:
            self._failed_pending(job)
            raise Unavailable("no_playable_articles", skipped=excluded)
        seconds = self._position(
            items[0]["artifact"], items[0].get("position", {"kind": "start"}), items[0].get("saved")
        )
        items[0]["start_seconds"] = seconds
        plan = {
            "items": items,
            "selection": saved.get("selection") or selection,
            "speed": args.get("speed", saved.get("speed", 1.0)),
            "volume": saved.get("volume", self.volume),
            "after_article": args.get(
                "after_article",
                saved.get("after_article", "continue" if len(items) > 1 else "stop"),
            ),
            "skip": args.get("skip", saved.get("skip", [])),
            "plan_id": identifier("plan"),
        }
        if not self.pending or self.pending["generation"] != generation:
            return self._result(
                status="unavailable",
                reason="superseded",
                artifacts=[public(items[0]["artifact"])],
                operation_committed=False,
            )
        self.pending.update(ready=True, plan=plan)
        if self.autoplay and not self.conversing:
            self._commit_pending()
            job["operation_committed"] = True
        return self._result(
            plan_id=plan["plan_id"],
            selection=self._selection_projection(selection),
            resolved_scope=selection["resolved_scope"],
            coverage=selection["coverage"],
            playback=self._playback(),
            queue=self._queue_projection(),
            duplicates=duplicates,
            skipped=excluded,
            pending_ready=bool(self.pending),
            operation_committed=job["operation_committed"],
        )

    def _position(self, artifact: Json, position: Json, saved: Json | None = None) -> float:
        kind = position["kind"]
        duration = artifact["duration_seconds"]
        if kind == "start":
            return 0.0
        if kind in {"saved", "interruption"}:
            anchor = self.interruption if kind == "interruption" else saved
            if not anchor or anchor.get("artifact_id") is None:
                if anchor and anchor.get("articles"):
                    return 0.0  # An idle browse bookmark has deliberately no timestamp.
                raise Unavailable("saved_position_absent")
            if anchor["artifact_id"] != artifact["artifact_id"]:
                raise Unavailable("source_change_position", alternatives=["start", "mapped_block"])
            return min(duration, max(0.0, float(anchor["seconds"])))
        if kind == "seconds":
            if position["artifact_id"] != artifact["artifact_id"]:
                invalid("De tijdpositie hoort bij een andere audiokopie.")
            return min(duration, max(0.0, float(position["seconds"])))
        if kind == "block" and (
            position.get("article_id") != artifact["article_id"]
            or position.get("version_id") != artifact.get("version_id")
        ):
            raise Unavailable("content_version_changed")
        points = artifact.get("alignment", [])
        if not points:
            raise Unavailable("unaligned_audio", alternatives=["seconds", "start"])
        if kind == "block":
            matches = [point for point in points if point["block_id"] == position["block_id"]]
        else:
            pinned: Json = artifact.get("transcript") or {}
            article = self._article_local(artifact["article_id"])
            source_blocks: list[Json] = pinned.get("blocks", article.get("blocks", []))
            if not pinned and article.get("version_id") != artifact.get("version_id"):
                raise Unavailable("content_version_changed")
            blocks = [
                block
                for block in source_blocks
                if text_matches('"' + position["text"] + '"', block["text"])
            ]
            if len(blocks) > 1:
                raise Unavailable(
                    "ambiguous_phrase", candidates=[block["block_id"] for block in blocks]
                )
            matches = [
                point for point in points if blocks and point["block_id"] == blocks[0]["block_id"]
            ]
        if not matches:
            raise Unavailable("unaligned_audio", alternatives=["seconds", "start"])
        return float(matches[0]["seconds"])

    def _commit_pending(self) -> None:
        if (
            not self.pending
            or not self.pending.get("ready")
            or not self.autoplay
            or self.conversing
        ):
            return
        plan = self.pending["plan"]
        job_id = self.pending["job_id"]
        first = plan["items"][0]
        self.player.start(
            first["artifact"],
            seconds=first.get("start_seconds", 0),
            speed=plan["speed"],
            volume=plan["volume"],
        )
        self.current = first
        self.queue = plan["items"][1:]
        self.plan_selection = plan["selection"]
        self.plan_id = plan["plan_id"]
        self.speed = plan["speed"]
        self.volume = plan["volume"]
        self.after_article = plan["after_article"]
        self.skip_policy = plan["skip"]
        self.pending = None
        self.waiting = False
        self.playback_revision += 1
        self._history_suppressed.discard(first["article_id"])
        self._checkpoint()
        self._prefetch()
        if job_id in self.jobs:
            job = self.jobs[job_id]
            job["operation_committed"] = True
            if job.get("result") and "error" not in job["result"]:
                job["result"].update(
                    operation_committed=True,
                    pending_ready=False,
                    playback=self._playback(),
                    queue=self._queue_projection(),
                )

    def _prefetch(self) -> None:
        if self._closed or not self.queue or self.advance_task and not self.advance_task.done():
            return
        item = self.queue[0]
        if item.get("state") != "pending":
            return
        self.advance_task = asyncio.create_task(self._prepare_next(item), name="nrc-next-artifact")
        self.advance_task.add_done_callback(lambda _task: self._prefetch())

    async def _prepare_next(self, item: Json) -> None:
        item["state"] = "preparing"
        try:
            await self._prepare_item(
                item,
                local_only=item.get("access") == "local_only",
                require_cached=item.get("require_cached", False),
            )
        except (NRCError, Unavailable) as exc:
            item.update(
                state="unavailable",
                failure=exc.result() if isinstance(exc, Unavailable) else exc.envelope(),
            )
        except asyncio.CancelledError:
            if item.get("state") == "preparing":
                item["state"] = "pending"
            raise
        except Exception as exc:
            item.update(
                state="unavailable",
                failure={"reason": "preparation_failed", "exception_type": type(exc).__name__},
            )
        if (
            self.queue
            and self.queue[0] is item
            and not self.current
            and self.autoplay
            and not self.conversing
        ):
            self._advance()

    def _ended(self) -> None:
        if self.replay_anchor is not None:
            self.player.pause()
            self.player.seek(self.replay_anchor)
            self.replay_anchor = None
            self.autoplay = False
            self.playback_revision += 1
            return
        if self.current:
            aid = self.current["article_id"]
            record = self._history_record(completed=True)
            writes: list[tuple[str, str, Json]] = []
            if record:
                writes.extend(
                    [("history", aid, record), ("plan", "last", self._checkpoint_snapshot())]
                )
            self.journal.apply(writes)
            self.current = None
            self.playback_revision += 1
        if self.after_article == "continue" and self.autoplay and not self.conversing:
            self._advance()
        else:
            self.autoplay = False

    def _advance(self) -> None:
        if self.pending or self.conversing:
            return
        while self.queue:
            item = self.queue[0]
            if item["state"] == "unavailable":
                if "unavailable" in self.skip_policy:
                    self.queue.pop(0)
                    self.playback_revision += 1
                    continue
                self.waiting = True
                self.autoplay = False
                self.playback_revision += 1
                self._checkpoint()
                return
            if item["state"] != "ready":
                self._prefetch()
                return
            self.player.start(
                item["artifact"],
                seconds=item.get("start_seconds", 0),
                speed=self.speed,
                volume=self.volume,
            )
            self.current = self.queue.pop(0)
            self._history_suppressed.discard(item["article_id"])
            self.waiting = False
            self.playback_revision += 1
            self._checkpoint()
            self._prefetch()
            return
        self.autoplay = False
        self.waiting = False

    def _progress(self, _seconds: float) -> None:
        if self.player.snapshot().get("state") == "error":
            self.autoplay = False
            self.playback_revision += 1
            self._checkpoint()
        elif time.monotonic() - self._last_checkpoint >= 5:
            self._checkpoint()

    def _history_record(self, *, completed: bool = False) -> Json | None:
        if not self.current or self.current["article_id"] in self._history_suppressed:
            return None
        snapshot = self.player.snapshot()
        prior = self.journal.get("history", self.current["article_id"]) or {}
        whole = self.current.get("artifact", {}).get("whole", True)
        completed = completed and whole
        return {
            "article_id": self.current["article_id"],
            "title": self.current["article"].get("title"),
            "occurrences": self.current["article"].get("occurrences", []),
            "artifact_id": self.current.get("artifact_id"),
            "whole": whole,
            "seconds": snapshot.get("seconds", 0),
            "duration_seconds": snapshot.get("duration_seconds"),
            "state": "completed" if completed or prior.get("state") == "completed" else "partial",
            "origin": "played_to_end" if completed else prior.get("origin", "playback"),
            "updated_at": now(),
        }

    def _checkpoint_snapshot(self) -> Json:
        items = ([self.current] if self.current else []) + self.queue
        snapshot = self.player.snapshot()
        saved: Json = {
            "article_id": self.current["article_id"] if self.current else None,
            "artifact_id": self.current.get("artifact_id") if self.current else None,
            "seconds": snapshot.get("seconds", 0) if self.current else None,
            "item": copy.deepcopy(self.current),
            "items": [self._saved_item(item) for item in items],
            "articles": [copy.deepcopy(item["article"]) for item in items],
            "scope": self.plan_selection.get("resolved_scope", {}) if self.plan_selection else {},
            "selection": copy.deepcopy(self.plan_selection),
            "speed": self.speed,
            "volume": self.volume,
            "after_article": self.after_article,
            "skip": self.skip_policy,
            "plan_id": self.plan_id,
            "updated_at": now(),
        }
        return self._trim_saved_plan(saved, self._history_suppressed)

    @staticmethod
    def _saved_item(item: Json) -> Json:
        return {
            key: copy.deepcopy(value)
            for key, value in item.items()
            if key not in {"artifact", "saved", "position"}
        }

    def _checkpoint(self) -> None:
        writes: list[tuple[str, str, Json]] = []
        record = self._history_record()
        if record:
            writes.append(("history", record["article_id"], record))
        if self.current and self.current["article_id"] not in self._history_suppressed:
            writes.append(("plan", "last", self._checkpoint_snapshot()))
        if writes:
            self.journal.apply(writes)
        self._last_checkpoint = time.monotonic()

    def _pause(self, *, save: bool = True) -> None:
        if self.player.is_playing:
            self.player.pause()
        self.playback_revision += 1
        if save:
            self._checkpoint()

    def interrupt(self) -> None:
        """Silence on local speech before any remote round trip or LLM tool call."""
        if self._closed:
            return
        if self.current and self.player.is_playing:
            self._pause()
            self.interruption = self._checkpoint_snapshot()
        else:
            self.player.pause()
            self.playback_revision += 1
        self.autoplay = False
        if self.pending:
            self.pending["autoplay"] = False

    def conversation(self, active: bool) -> None:
        if self._closed:
            return
        self.conversing = active
        if active and self.player.is_playing:
            self._pause()
        elif not active and self.autoplay and (self.start_task is None or self.start_task.done()):
            self.start_task = asyncio.create_task(
                self._start_when_idle(), name="nrc-output-handoff"
            )

    async def _start_when_idle(self) -> None:
        # Model turn-complete can precede its last physical output callback.
        hal = self.player.hal
        while hal is not None and hal.is_playing() and not self._closed and not self.conversing:
            await asyncio.sleep(0.02)
        if self._closed or self.conversing or not self.autoplay:
            return
        if self.pending:
            self._commit_pending()
        elif self.current:
            if self.current.pop("_needs_start", False):
                self.player.start(
                    self.current["artifact"],
                    seconds=self.current.get("start_seconds", 0),
                    speed=self.speed,
                    volume=self.volume,
                )
            else:
                self.player.resume()
        else:
            self._advance()

    def _playback(self) -> Json:
        snapshot = self.player.snapshot()
        return {
            **snapshot,
            "revision": self.playback_revision,
            "plan_id": self.plan_id,
            "state": "waiting_for_item"
            if self.waiting
            else "preparing"
            if self.pending and not self.pending.get("ready")
            else snapshot["state"],
            "current": self._item_projection(self.current) if self.current else None,
            "source": self.current.get("actual_source") if self.current else None,
            "narration": self.current.get("narration") if self.current else None,
            "local_only_ready": bool(self.current and self.current.get("artifact_id")),
            "after_article": self.after_article,
            "skip": self.skip_policy,
            "pending": {key: value for key, value in (self.pending or {}).items() if key != "plan"},
            "interruption": {
                key: (self._item_projection(value) if key == "item" and value else public(value))
                for key, value in (self.interruption or {}).items()
                if key in {"article_id", "artifact_id", "seconds", "item", "updated_at"}
            },
            "timer": {
                **self.timer,
                "remaining_seconds": max(0, self.timer["deadline"] - time.monotonic()),
            }
            if self.timer
            else None,
        }

    def _queue_projection(self) -> Json:
        rows = [
            {
                **self._item_projection(item),
                "duration_seconds": item.get("artifact", {}).get("duration_seconds"),
            }
            for item in self.queue
        ]
        measured = sum(row["duration_seconds"] or 0 for row in rows)
        return {
            "items": rows,
            "count": len(rows),
            "measured_seconds": measured,
            "unknown_duration_count": sum(row["duration_seconds"] is None for row in rows),
            "unavailable_count": sum(row["state"] == "unavailable" for row in rows),
        }

    def _item_projection(self, item: Json) -> Json:
        return {
            key: public(value)
            for key, value in item.items()
            if key not in {"article", "artifact", "saved", "position"}
        } | {"article": self._menu_article(item["article"])}

    def _control(self, args: Json) -> Json:
        command = args["command"]
        expected = args.get("expected_playback_revision")
        if (
            expected is not None
            and expected != self.playback_revision
            and command not in {"pause", "stop"}
        ):
            return self._clarify("state_changed", playback=self._playback())
        if command in {"pause", "stop", "resume", "restart", "seek", "skip"}:
            self._cancel_replay()
        changed: list[str] = []
        if command in {"pause", "stop"}:
            self._pause()
            self.autoplay = False
            if command == "stop":
                self.player.stop()
                self.generation += 1
                self.pending = None
            elif self.pending:
                self.pending["autoplay"] = False
        elif command == "resume":
            if args.get("position"):
                if not self.interruption or not self.interruption.get("item"):
                    raise Unavailable("saved_position_absent")
                anchor = self.interruption
                item = copy.deepcopy(anchor["item"])
                artifact = self.media.get(item["artifact_id"])
                if not artifact:
                    raise Unavailable("not_offline_ready")
                self.generation += 1
                self.pending = None
                self.current = item
                self.queue = copy.deepcopy(anchor["items"][1:])
                for queued in self.queue:
                    ready = (
                        self.media.get(queued["artifact_id"])
                        if queued.get("artifact_id")
                        else self.media.find(queued["article_id"], queued["narration"])
                    )
                    if ready:
                        queued.update(
                            artifact=ready, artifact_id=ready["artifact_id"], state="ready"
                        )
                    elif queued.get("state") != "unavailable":
                        queued["state"] = "pending"
                self.after_article = anchor["after_article"]
                self.skip_policy = copy.deepcopy(anchor["skip"])
                self.speed, self.volume = anchor["speed"], anchor["volume"]
                self.plan_id = anchor.get("plan_id")
                self.plan_selection = copy.deepcopy(anchor.get("selection")) or self._selection(
                    anchor["articles"], anchor["scope"]
                )
                item["artifact"] = artifact
                item["start_seconds"] = anchor["seconds"]
                if self.conversing:
                    item["_needs_start"] = True
                else:
                    self.player.start(
                        artifact, seconds=anchor["seconds"], speed=self.speed, volume=self.volume
                    )
            self.autoplay = True
            if self.pending:
                if self.pending.get("ready") and not self.conversing:
                    self._commit_pending()
            elif self.current and not self.conversing:
                self.player.resume()
            elif not self.current and not self.conversing:
                if self.queue and self.queue[0]["state"] == "unavailable":
                    # Explicit retry starts a new preparation job, never hidden network control work.
                    raise Unavailable(
                        "waiting_for_item",
                        alternatives=["nrc_listen_retry", "skip", "change_source"],
                    )
                self._advance()
            self.playback_revision += 1
            self._history_suppressed.discard(self.current["article_id"] if self.current else "")
            self._checkpoint()
        elif command in {"restart", "seek", "replay"}:
            if not self.current or not self.current.get("artifact"):
                raise Unavailable("nothing_playing")
            artifact = self.current["artifact"]
            seconds = self.player.snapshot()["seconds"]
            if command == "restart":
                self.player.seek(0)
                if not self.conversing:
                    self.player.resume()
                self.autoplay = True
            elif command == "replay":
                anchor = (
                    self.interruption["seconds"]
                    if self.interruption
                    and self.interruption.get("artifact_id") == artifact["artifact_id"]
                    else seconds
                )
                self.replay_anchor = anchor
                if self.replay_task and not self.replay_task.done():
                    self.replay_task.cancel()
                self.player.seek(max(0, anchor - args.get("replay_seconds", 10)))
                if not self.conversing:
                    self.player.resume()
                self.autoplay = True
                self.replay_task = asyncio.create_task(
                    self._finish_replay(anchor, self.generation), name="nrc-replay"
                )
            elif "structure" in args:
                unit = args["structure"]["unit"]
                blocks = self.current["article"].get("blocks", [])
                eligible = {
                    block["block_id"]
                    for block in blocks
                    if block["kind"] == ("heading" if unit == "heading" else "paragraph")
                }
                points = [
                    point
                    for point in artifact.get("alignment", [])
                    if point["block_id"] in eligible
                ]
                forward = args["structure"]["direction"] == "next"
                candidates = [
                    point["seconds"]
                    for point in points
                    if (
                        point["seconds"] > seconds + 0.1
                        if forward
                        else point["seconds"] < seconds - 0.1
                    )
                ]
                if not candidates:
                    raise Unavailable("unaligned_audio" if not points else "end_of_scope")
                self.player.seek(min(candidates) if forward else max(candidates))
            elif "position" in args:
                self.player.seek(
                    self._position(artifact, args["position"], self._checkpoint_snapshot())
                )
            else:
                self.player.seek(seconds + args["relative_seconds"])
            self.playback_revision += 1
            self._checkpoint()
        elif command == "settings":
            self.speed = min(
                2, max(0.5, args.get("speed", self.speed + args.get("speed_delta", 0)))
            )
            self.volume = min(
                1, max(0, args.get("volume", self.volume + args.get("volume_delta", 0)))
            )
            self.player.settings(speed=self.speed, volume=self.volume)
            self.after_article = args.get("after_article", self.after_article)
            if "skip" in args:
                self.skip_policy = args["skip"]
                retained: list[Json] = []
                for item in self.queue:
                    completed = (self.journal.get("history", item["article_id"]) or {}).get(
                        "state"
                    ) == "completed"
                    if (
                        "completed" in self.skip_policy
                        and completed
                        or "unavailable" in self.skip_policy
                        and item["state"] == "unavailable"
                    ):
                        changed.append(item["queue_item_id"])
                    else:
                        retained.append(item)
                self.queue = retained
            self.playback_revision += 1
            self._checkpoint()
        elif command == "timer":
            if self.timer_task:
                self.timer_task.cancel()
            self.timer = None
            if args.get("timer"):
                self.timer = {
                    **args["timer"],
                    "deadline": time.monotonic() + args["timer"]["seconds"],
                }
                self.timer_task = asyncio.create_task(
                    self._timer_elapsed(copy.deepcopy(self.timer)), name="nrc-timer"
                )
            self.playback_revision += 1
        elif command == "skip":
            self.player.stop()
            self._checkpoint()
            if self.current:
                changed.append(self.current["queue_item_id"])
                self.current = None
            elif self.queue:
                changed.append(self.queue.pop(0)["queue_item_id"])
            self.waiting = False
            self.autoplay = True
            self.playback_revision += 1
            if not self.conversing:
                self._advance()
            self._checkpoint()
        elif command == "remove":
            ids = set(args["queue_item_ids"])
            if not ids <= {item["queue_item_id"] for item in self.queue}:
                return self._clarify("queue_changed", queue=self._queue_projection())
            self.queue = [item for item in self.queue if item["queue_item_id"] not in ids]
            changed = list(ids)
            self.playback_revision += 1
            self._checkpoint()
        elif command == "clear_queue":
            changed = [item["queue_item_id"] for item in self.queue]
            self.queue = []
            self.playback_revision += 1
            self._checkpoint()
        elif command == "cancel_job":
            job_id = args["job_id"]
            if job_id not in self.jobs:
                raise Unavailable("expired_reference")
            job = self.jobs[job_id]
            task = self.tasks.get(job_id)
            if task and not task.done():
                task.cancel()
                if job["state"] == "queued":
                    # A task cancelled before its first instruction has no finally.
                    job.update(
                        state="cancelled",
                        stage="cancelled",
                        finished_at=now(),
                        result=self._result(status="unavailable", reason="cancelled"),
                    )
                    delivery = asyncio.create_task(
                        self.events.put(
                            {
                                "kind": "nrc_job_completed",
                                "job_id": job_id,
                                "operation_id": job["operation_id"],
                                "origin_function_call_id": job["origin_function_call_id"],
                                "result": job["result"],
                            }
                        ),
                        name="nrc-cancelled-job-event",
                    )
                    self.delivery_tasks.add(delivery)
                    delivery.add_done_callback(self.delivery_tasks.discard)
            if self.pending and self.pending["job_id"] == job_id:
                self.generation += 1
                self.pending = None
                self.autoplay = False
                self.playback_revision += 1
            return self._result(
                job=public(job),
                cancellation_requested=bool(task and not task.done()),
                committed_artifact_ids=job.get("committed_artifact_ids", []),
                operation_committed=True,
            )
        return self._result(
            playback=self._playback(),
            queue=self._queue_projection(),
            changed_queue_item_ids=changed,
            operation_committed=True,
        )

    def _cancel_replay(self) -> None:
        if self.replay_task and not self.replay_task.done():
            self.replay_task.cancel()
        self.replay_anchor = None

    async def _finish_replay(self, anchor: float, generation: int) -> None:
        while not self._closed and self.generation == generation:
            if self.player.snapshot()["seconds"] >= anchor:
                self.player.pause()
                self.player.seek(anchor)
                self.autoplay = False
                self.replay_anchor = None
                self.playback_revision += 1
                return
            if not self.autoplay:
                return
            await asyncio.sleep(0.02)

    async def _timer_elapsed(self, timer: Json) -> None:
        await asyncio.sleep(max(0, timer["deadline"] - time.monotonic()))
        if self._closed or self.timer != timer:
            return
        self.timer = None
        if timer["effect"] == "stop":
            self._control({"command": "stop"})
        else:
            was_playing = self.player.is_playing
            self.player.pause()
            hal = self.player.hal
            if hal is not None:
                try:
                    await hal.play_opening_cue(timeout=2.0)
                except Exception:
                    self.autoplay = False
            if was_playing and self.autoplay and not self.conversing:
                self.player.resume()
        await self.events.put(
            {
                "kind": "nrc_timer_elapsed",
                "effect": timer["effect"],
                "playback_revision": self.playback_revision,
            }
        )

    def _confirmation(self, operation: str, ids: list[str], args: Json) -> Json | None:
        scope = {key: value for key, value in args.items() if key != "confirmation_id"}
        if not args.get("confirmation_id") and len(ids) <= 1:
            return None
        affected = set(ids)
        if operation == "history.forget":
            last = self.journal.get("plan", "last")
            content: Json = {
                "history": {aid: self.journal.get("history", aid) for aid in ids},
                "bookmarks": [
                    row
                    for row in self.journal.rows("bookmark")
                    if any(article["article_id"] in affected for article in row["articles"])
                ],
                "last": last
                if last and any(article["article_id"] in affected for article in last["articles"])
                else None,
            }
        else:
            content = {
                "assets": sorted(
                    (asset for asset in self.media.assets() if asset["artifact_id"] in affected),
                    key=lambda asset: asset["artifact_id"],
                )
            }
        supplied = args.get("confirmation_id")
        if supplied:
            plan = self.confirmations.pop(supplied, None)
            if (
                not plan
                or plan["expires_at"] < time.monotonic()
                or plan["operation"] != operation
                or plan["ids"] != ids
                or plan["scope"] != scope
                or plan["content"] != content
            ):
                return self._clarify("confirmation_expired_or_changed")
            return None
        cid = identifier("confirm")
        self.confirmations[cid] = {
            "operation": operation,
            "ids": list(ids),
            "scope": copy.deepcopy(scope),
            "content": copy.deepcopy(content),
            "expires_at": time.monotonic() + 300,
        }
        return self._result(
            status="confirmation_required",
            confirmation_id=cid,
            operation=operation,
            affected_ids=ids,
            count=len(ids),
            expires_in_seconds=300,
            operation_committed=False,
        )

    @staticmethod
    def _trim_saved_plan(saved: Json, ids: set[str]) -> Json:
        """Remove only the selected article references, never transfer their timestamp."""

        def trim(value: Any) -> Any:
            if isinstance(value, list):
                return [
                    trim(item)
                    for item in cast(list[Any], value)
                    if not isinstance(item, dict) or item.get("article_id") not in ids
                ]
            if not isinstance(value, dict):
                return value
            row = cast(Json, value)
            if row.get("article_id") in ids and "articles" not in row:
                return None
            result = {
                key: [aid for aid in item if aid not in ids] if key == "article_ids" else trim(item)
                for key, item in row.items()
            }
            if row.get("article_id") in ids:
                for key in ("article_id", "artifact_id", "seconds", "item"):
                    result[key] = None
            return result

        return cast(Json, trim(saved))

    @staticmethod
    def _trim_saved_records(
        bookmarks: list[Json], last: Json | None, ids: set[str]
    ) -> tuple[list[tuple[str, str, Json]], list[tuple[str, str]]]:
        writes: list[tuple[str, str, Json]] = []
        deletes: list[tuple[str, str]] = []
        records = [("bookmark", row["bookmark_id"], row) for row in bookmarks]
        if last is not None:
            records.append(("plan", "last", last))
        for kind, key, saved in records:
            if not any(article["article_id"] in ids for article in saved["articles"]):
                continue
            trimmed = NRCProvider._trim_saved_plan(saved, ids)
            if trimmed["articles"]:
                writes.append((kind, key, trimmed))
            else:
                deletes.append((kind, key))
        return writes, deletes

    def _history(self, args: Json) -> Json:
        action = args["action"]
        selection = self._resolve_local(args["target"]) if "target" in args else None
        if selection is not None and not self._complete(selection):
            return self._clarify("partial_selection", coverage=selection["coverage"])
        ids = [row["article_id"] for row in selection["articles"]] if selection else None
        history = self.journal.rows("history")
        bookmarks = self.journal.rows("bookmark")
        if action == "show":
            rows = [row for row in history if ids is None or row["article_id"] in ids]
            saved = [
                row
                for row in bookmarks
                if ids is None or any(article["article_id"] in ids for article in row["articles"])
            ]
            if args.get("cursor"):
                continuation = self._reference(self.cursors, args["cursor"])
                if continuation["kind"] != "history" or continuation["target"] != args.get(
                    "target"
                ):
                    invalid("Deze cursor hoort bij andere geschiedenis.")
                rows = continuation["rows"]
                saved = continuation["bookmarks"]
                offset = continuation["offset"]
            else:
                offset = 0
            limit = args.get("limit", 5)
            cursor = None
            if offset + limit < max(len(rows), len(saved)):
                cursor = identifier("cursor")
                self.cursors[cursor] = {
                    "kind": "history",
                    "rows": rows,
                    "bookmarks": saved,
                    "offset": offset + limit,
                    "target": args.get("target"),
                }
            return self._result(
                history=rows[offset : offset + limit],
                bookmarks=public(saved[offset : offset + limit]),
                total=len(rows),
                bookmark_total=len(saved),
                next_cursor=cursor,
                last_listened=public(self.journal.get("plan", "last")),
            )
        assert selection is not None and ids is not None
        if action == "mark":
            writes: list[tuple[str, str, Json]] = []
            for article in selection["articles"]:
                aid = article["article_id"]
                record = {
                    "article_id": aid,
                    "title": article.get("title"),
                    "occurrences": article.get("occurrences", []),
                    "state": args["state"],
                    "seconds": 0,
                    "origin": "explicit_mark",
                    "updated_at": now(),
                }
                writes.append(("history", aid, record))
                self._history_suppressed.add(aid)
            deletes: list[tuple[str, str]] = []
            if args["state"] == "unheard":
                trimmed, deletes = self._trim_saved_records(
                    bookmarks, self.journal.get("plan", "last"), set(ids)
                )
                writes.extend(trimmed)
            self.journal.apply(writes, deletes)
            return self._result(
                affected_article_ids=ids,
                state=args["state"],
                origin="explicit_mark",
                operation_committed=True,
            )
        if action == "bookmark":
            saved = selection.get("saved")
            if saved and saved.get("artifact_id"):
                bookmark = copy.deepcopy(saved)
            else:
                bookmark: Json = {
                    "articles": copy.deepcopy(selection["articles"]),
                    "scope": selection["resolved_scope"],
                    "items": [],
                    "artifact_id": None,
                    "seconds": None,
                }
            bid = identifier("bookmark")
            bookmark.update(bookmark_id=bid, created_at=now())
            self.journal.apply([("bookmark", bid, bookmark)])
            return self._result(
                bookmark=public(bookmark), bookmark_id=bid, operation_committed=True
            )
        # Forget history only; files and in-flight player remain untouched.
        confirmation = self._confirmation("history.forget", ids, args)
        if confirmation:
            return confirmation
        deletes = [("history", aid) for aid in ids]
        writes, trimmed_deletes = self._trim_saved_records(
            bookmarks, self.journal.get("plan", "last"), set(ids)
        )
        deletes.extend(trimmed_deletes)
        self.journal.apply(writes, deletes)
        self._history_suppressed.update(ids)
        return self._result(
            forgotten_article_ids=ids, audio_deleted=False, operation_committed=True
        )

    def _library_local(self, args: Json) -> Json:
        if args["action"] == "check_fidelity":
            for aid in args["artifact_ids"]:
                if not self.media.get(aid):
                    raise Unavailable("not_offline_ready", artifact_id=aid)
            raise Unavailable(
                "fidelity_check_unconfigured",
                explanation="Geen geconfigureerde en toegestane transcriptiedienst; geen perfect-verbatimgarantie.",
            )
        assets = self.media.assets()
        if args.get("artifact_ids"):
            ids = list(dict.fromkeys(args["artifact_ids"]))
            known = {asset["artifact_id"] for asset in assets}
            if not set(ids) <= known:
                raise Unavailable("expired_reference")
        else:
            selection = self._resolve_local(args["target"])
            article_ids = {row["article_id"] for row in selection["articles"]}
            dates = selection["resolved_scope"].get("edition_dates", [])
            ids = [
                asset["artifact_id"]
                for asset in assets
                if (asset.get("article_id") in article_ids or asset.get("edition_date") in dates)
                and (not args.get("format") or asset.get("format", "audio") == args["format"])
                and (
                    not args.get("narration")
                    or self._same_narration(asset.get("narration", {}), args["narration"])
                )
            ]
        confirmation = self._confirmation("library.delete", ids, args)
        if confirmation:
            confirmation["bytes"] = sum(
                asset.get("bytes", 0) for asset in assets if asset["artifact_id"] in ids
            )
            return confirmation
        in_use = {
            item.get("artifact_id")
            for item in ([self.current] if self.current else []) + self.queue
        }
        if self.pending and self.pending.get("ready"):
            in_use.update(item.get("artifact_id") for item in self.pending["plan"]["items"])
        removed: list[str] = []
        retained: list[str] = []
        for aid in cast(list[str], ids):
            if aid in in_use:
                retained.append(aid)
            elif self.media.delete(aid):
                removed.append(aid)
        return self._result(
            deleted_artifact_ids=removed,
            in_use_artifact_ids=retained,
            history_deleted=False,
            operation_committed=bool(removed),
        )

    async def _library(self, args: Json, job: Json) -> Json:
        local_only = args.get("access") == "local_only"
        selection = await self._resolve(args["target"], local_only=local_only)
        if not self._complete(selection):
            return self._clarify("partial_selection", coverage=selection["coverage"])
        if args["action"] == "compare_excerpt":
            if len(selection["articles"]) != 1:
                return self._clarify("one_article_required")
            # No source-backed native text alignment has been established. Do not
            # spend Gemini tokens on an excerpt that cannot form the promised pair.
            article = self.source.cached_article(selection["articles"][0]["article_id"])
            extent = args["extent"]
            if article and extent["version_id"] != article.get("version_id"):
                raise Unavailable("content_version_changed")
            if article:
                blocks = [
                    block
                    for block in article.get("blocks", [])
                    if block["block_id"] in extent["block_ids"]
                ]
                if len(blocks) != len(set(extent["block_ids"])):
                    raise Unavailable("block_absent")
                if len(blocks) > 3 or sum(len(words(block["text"])) for block in blocks) > 1000:
                    invalid(
                        "Een vergelijking mag maximaal drie tekstblokken en duizend woorden bevatten."
                    )
            raise Unavailable(
                "unaligned_audio",
                alternatives=["user_chosen_native_seconds_interval", "gemini_excerpt"],
            )
        artifacts: list[Json] = []
        failures: list[Json] = []
        estimates: list[Json] = []
        if args.get("format") == "pdf":
            original = args.get("_original_target", args["target"])
            query = original.get("query")
            edition_export = (
                query is not None and not (set(query) & {"sections", "page", "filters"})
            ) or args.get("_pdf_edition", False)
            references = (
                [
                    ("edition_date", date)
                    for date in selection["resolved_scope"].get("edition_dates", [])
                ]
                if edition_export
                else [("article_id", row["article_id"]) for row in selection["articles"]]
            )
            for key, value in references:
                try:
                    if key == "edition_date":
                        document = (
                            self.source.cached_edition(value)
                            if local_only
                            else await self.source.edition(value)
                        )
                    else:
                        document = (
                            self.source.cached_article(value)
                            if local_only
                            else await self.source.article(
                                value, refresh=args["action"] == "refresh"
                            )
                        )
                    if document is None:
                        if not local_only:
                            raise Unavailable("pdf_export_unavailable")
                        document = {key: value}  # Identity-only lookup of an existing local PDF.
                    artifact = await self.media.pdf(
                        document, refresh=args["action"] == "refresh", local_only=local_only
                    )
                    artifacts.append(artifact)
                    job.setdefault("committed_artifact_ids", []).append(artifact["artifact_id"])
                    job["operation_committed"] = True
                except (NRCError, Unavailable) as exc:
                    failures.append(
                        {
                            key: value,
                            **(exc.result() if isinstance(exc, Unavailable) else exc.envelope()),
                        }
                    )
        else:
            job["progress"]["total"] = len(selection["articles"])
            for selected in selection["articles"]:
                aid = selected["article_id"]
                try:
                    article = (
                        self.source.cached_article(aid)
                        if local_only
                        else await self.source.article(aid, refresh=args["action"] == "refresh")
                    )
                    if article is None:
                        raise Unavailable("not_offline_ready")
                    if args["action"] == "estimate":
                        estimates.append(await self.media.estimate(article, args["narration"]))
                    else:
                        job["stage"] = (
                            "downloading"
                            if args.get("narration", {}).get("source", "nrc") == "nrc"
                            else "generating"
                        )
                        artifact = await self.media.prepare(
                            article,
                            args.get("narration"),
                            refresh=args["action"] == "refresh",
                            extent=args.get("extent"),
                            local_only=local_only,
                        )
                        artifacts.append(artifact)
                        job.setdefault("committed_artifact_ids", []).append(artifact["artifact_id"])
                        job["operation_committed"] = True
                except (NRCError, Unavailable) as exc:
                    failures.append(
                        {
                            "article_id": aid,
                            **(exc.result() if isinstance(exc, Unavailable) else exc.envelope()),
                        }
                    )
                job["progress"]["completed"] += 1
        return self._result(
            status="partial" if failures else "ready",
            artifacts=public(artifacts),
            estimates=estimates,
            failures=failures,
            resolved_scope=selection["resolved_scope"],
            coverage=selection["coverage"],
            operation_committed=job["operation_committed"],
            bytes=sum(artifact.get("bytes", 0) for artifact in artifacts),
        )

    def _status(self, args: Json) -> Json:
        selected_ids: set[str] | None = None
        if args.get("target"):
            selection = self._resolve_local(args["target"])
            selected_ids = {row["article_id"] for row in selection["articles"]}
        include = args.get("include", ["browse", "playback", "queue", "jobs"])
        limit = args.get("limit", 5)
        result = self._result(as_of=now())
        for field in include:
            if field == "browse":
                result[field] = copy.deepcopy(self.browse)
            elif field == "playback":
                result[field] = self._playback()
            elif field == "queue":
                projection = self._queue_projection()
                if selected_ids is not None:
                    projection["items"] = [
                        row for row in projection["items"] if row["article_id"] in selected_ids
                    ]
                    projection["count"] = len(projection["items"])
                    projection["measured_seconds"] = sum(
                        row["duration_seconds"] or 0 for row in projection["items"]
                    )
                    projection["unknown_duration_count"] = sum(
                        row["duration_seconds"] is None for row in projection["items"]
                    )
                    projection["unavailable_count"] = sum(
                        row["state"] == "unavailable" for row in projection["items"]
                    )
                result[field] = {**projection, "items": projection["items"][:limit]}
            elif field == "jobs":
                rows = list(self.jobs.values())
                if args.get("job_id"):
                    if args["job_id"] not in self.jobs:
                        raise Unavailable("expired_reference")
                    rows = [self.jobs[args["job_id"]]]
                result[field] = {"items": public(rows[-limit:]), "total": len(rows)}
            elif field == "assets":
                rows = self.media.assets()
                if selected_ids is not None:
                    rows = [row for row in rows if row.get("article_id") in selected_ids]
                result[field] = {
                    "items": public(rows[:limit]),
                    "total": len(rows),
                    "bytes": sum(row.get("bytes", 0) for row in rows),
                }
            elif field == "history":
                rows = self.journal.rows("history")
                if selected_ids is not None:
                    rows = [row for row in rows if row["article_id"] in selected_ids]
                result[field] = {
                    "items": rows[:limit],
                    "total": len(rows),
                    "bookmark_count": len(self.journal.rows("bookmark")),
                }
            elif field == "access":
                result[field] = copy.deepcopy(self.source.access)
            else:
                result[field] = {
                    "sources": ["nrc", "gemini"],
                    "model": MODEL,
                    "voices": sorted(VOICES),
                    "styles": sorted(STYLES),
                    "synthesis_key_configured": self.media.api_key_configured,
                    "last_synthesis_error": next(
                        (
                            job["result"]["error"]
                            for job in reversed(list(self.jobs.values()))
                            if job.get("result", {}).get("error", {}).get("code") == "nrc.synthesis"
                        ),
                        None,
                    ),
                    "model_availability": "not_freshly_probed",
                    "speed": {"minimum": 0.5, "maximum": 2, "pitch_preserving": True},
                    "native_alignment": False,
                    "generated_alignment": "chunk_starts_only",
                    "fidelity_check": False,
                    "pricing": "estimate_reports_source_and_date",
                    "archive": public(getattr(self.source, "discovery", {})),
                    "offline": "complete_validated_local_artifacts_only",
                    "output_configured": self.player.hal is not None,
                }
        if args.get("cursor"):
            continuation = self._reference(self.cursors, args["cursor"])
            if continuation["kind"] != "status" or continuation["signature"] != {
                k: v for k, v in args.items() if k not in {"cursor", "limit"}
            }:
                invalid("Deze cursor hoort bij een andere statusvraag.")
            result = copy.deepcopy(continuation["result"])
            offset = continuation["offset"]
            for field in include:
                if isinstance(result.get(field), dict) and "items" in result[field]:
                    result[field]["items"] = result[field]["items"][offset : offset + limit]
            result["next_cursor"] = self._status_cursor(
                continuation["result"], args, offset + limit
            )
            return result
        # Freeze complete local rows for continuation; individual snapshots stay bounded.
        full = copy.deepcopy(result)
        for field in ("queue", "jobs", "assets", "history"):
            if field not in include:
                continue
            if field == "queue":
                rows = self._queue_projection()["items"]
            elif field == "jobs":
                rows = (
                    [self.jobs[args["job_id"]]] if args.get("job_id") else list(self.jobs.values())
                )
            elif field == "assets":
                rows = self.media.assets()
            else:
                rows = self.journal.rows("history")
            if selected_ids is not None and field != "jobs":
                rows = [row for row in rows if row.get("article_id") in selected_ids]
            full[field]["items"] = public(rows)
            result[field]["items"] = public(rows[:limit])
        result["next_cursor"] = self._status_cursor(full, args, limit)
        return result

    def _status_cursor(self, snapshot: Json, args: Json, offset: int) -> str | None:
        if not any(
            isinstance(row, dict) and len(cast(Json, row).get("items", [])) > offset
            for row in snapshot.values()
        ):
            return None
        cursor = identifier("cursor")
        self.cursors[cursor] = {
            "kind": "status",
            "result": snapshot,
            "offset": offset,
            "signature": {
                key: value for key, value in args.items() if key not in {"cursor", "limit"}
            },
        }
        return cursor

    def cancel_calls(self, ids: tuple[str, ...]) -> None:
        """Fence server-cancelled function calls without undoing committed work."""
        cancelled = set(ids)
        for job_id, job in list(self.jobs.items()):
            if job.get("origin_function_call_id") in cancelled and (
                job["state"] in {"queued", "running"}
                or self.pending
                and self.pending["job_id"] == job_id
            ):
                self._control({"command": "cancel_job", "job_id": job_id})

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.autoplay = False
        self.generation += 1
        self.pending = None
        self.player.pause()
        self._checkpoint()
        tasks = (
            list(self.tasks.values())
            + list(self.delivery_tasks)
            + [
                task
                for task in (self.timer_task, self.replay_task, self.advance_task, self.start_task)
                if task
            ]
        )
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        errors: list[Exception] = []
        for closer in (self.player.close, self.media.close, self.source.close):
            try:
                await closer()
            except Exception as exc:
                errors.append(exc)
        self.journal.close()
        if errors:
            raise NRCError(
                "nrc.storage",
                "NRC-bronnen konden niet volledig worden afgesloten.",
                reason="io_failure",
            )
