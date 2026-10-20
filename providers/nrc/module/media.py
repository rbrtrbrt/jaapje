"""Immutable private NRC downloads and exact-model Gemini narration artifacts.

Only this module's internal artifact dictionaries contain local paths. Publication
requires complete decoding; synchronous lookup checks retained file identities,
never networks, hashes or decodes audio on the conversational fast path.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx

from .contracts import Json, NRCError, Unavailable
from .media_files import (
    combine_wav,
    durable_directory,
    durable_file,
    file_digest,
    fingerprint,
    storage_error,
    validate_audio,
    validate_pdf,
)
from .media_text import (
    CHUNK_VERSION,
    MODEL,
    STYLES,
    TEXT_VERSION,
    chunks,
    configuration,
    digest,
    source_configuration,
    transcript,
)

if TYPE_CHECKING:
    from .source import Source

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
_ARTIFACT_ID = re.compile(r"artifact_[0-9a-f]{32}\Z")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _synthesis(reason: str) -> NRCError:
    messages = {
        "key_missing": "Gemini narration requires a configured API key.",
        "key_rejected": "Gemini rejected the configured API credentials.",
        "quota": "Gemini narration quota is exhausted; no automatic retry was made.",
        "model_unavailable": "The exact gemini-3.8-flash-tts model is unavailable.",
        "network": "The Gemini narration request did not complete; it was not retried.",
        "incomplete_output": "Gemini did not return a complete validated narration.",
        "generation_failed": "Gemini narration failed; no provider or model fallback was used.",
    }
    retry = "backoff" if reason == "quota" else "retry" if reason == "network" else "none"
    return NRCError("nrc.synthesis", messages[reason], retry=retry, reason=reason)


class Media:
    """Local immutable artifact store with explicit network preparation operations."""

    def __init__(self, root: Path, source: Source, *, api_key: str | None = None) -> None:
        self.root = root / "media"
        self.source = source
        self._api_key = api_key
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._records: dict[str, Json] = {}
        self._metadata: dict[str, Json] = {}
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.root.chmod(0o700)
            for manifest in self.root.glob("artifact_*/manifest.json"):
                self._load(manifest)
            self._records = dict(
                sorted(
                    self._records.items(),
                    key=lambda item: item[1].get("created_at", ""),
                )
            )
        except OSError as error:
            raise storage_error(error) from error

    @property
    def api_key_configured(self) -> bool:
        return bool(self._api_key)

    def _load(self, manifest: Path) -> None:
        try:
            checksum = manifest.with_name("manifest.sha256")
            if manifest.is_symlink() or checksum.is_symlink() or manifest.parent.is_symlink():
                return
            if file_digest(manifest) != checksum.read_text().strip():
                return
            record = cast(Json, json.loads(manifest.read_text()))
            artifact_id = record["artifact_id"]
            if not isinstance(artifact_id, str) or not _ARTIFACT_ID.fullmatch(artifact_id):
                return
            if manifest.parent.name != artifact_id or record.get("manifest_version") != 1:
                return
            if not record.get("complete") or not isinstance(record.get("files"), list):
                return
            self._records[artifact_id] = record
            self._metadata[artifact_id] = {
                "manifest.json": fingerprint(manifest),
                "manifest.sha256": fingerprint(checksum),
            }
        except OSError, ValueError, KeyError, TypeError:
            # A torn/unreadable manifest is never offline readiness.
            return

    def _intact(self, record: Json) -> bool:
        try:
            directory = self.root / record["artifact_id"]
            if directory.is_symlink():
                return False
            metadata = self._metadata.get(record["artifact_id"])
            if not metadata:
                return False
            for name, retained in metadata.items():
                path = directory / name
                if path.is_symlink() or fingerprint(path) != retained:
                    return False
            files: list[Json] = record["files"]
            if not files or len({item["name"] for item in files}) != len(files):
                return False
            if record.get("main_file") not in {item["name"] for item in files}:
                return False
            if record.get("format") == "audio":
                duration = record.get("duration_seconds", 0)
                if (
                    not isinstance(duration, (float, int))
                    or not math.isfinite(duration)
                    or duration <= 0
                ):
                    return False
                chunk_rows: list[Json] = record.get("chunks", [])
                if record.get("source") == "gemini":
                    if not chunk_rows or any(not row.get("complete") for row in chunk_rows):
                        return False
                    if len(chunk_rows) != record.get("required_chunk_count"):
                        return False
                    if [row.get("index") for row in chunk_rows] != list(range(len(chunk_rows))):
                        return False
                    names = {item["name"] for item in files}
                    if any(row.get("file") not in names for row in chunk_rows):
                        return False
            for item in files:
                name = item["name"]
                if not isinstance(name, str) or Path(name).name != name or name in {".", ".."}:
                    return False
                path = directory / name
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or fingerprint(path) != item["fingerprint"]
                ):
                    return False
            return bool(record.get("complete"))
        except OSError, KeyError, TypeError, ValueError:
            return False

    def get(self, artifact_id: str) -> Json | None:
        record = self._records.get(artifact_id)
        if record is None or not self._intact(record):
            return None
        artifact = copy.deepcopy(record)
        artifact["path"] = str(self.root / artifact_id / record["main_file"])
        artifact["stored_bytes"] = record["stored_bytes"] + sum(
            item["size"] for item in self._metadata[artifact_id].values()
        )
        return artifact

    def assets(self) -> list[Json]:
        return [artifact for artifact_id in self._records if (artifact := self.get(artifact_id))]

    def find(self, article_id: str, narration: Json | None = None) -> Json | None:
        config = configuration(narration)
        sources = (
            ("nrc", "gemini") if config["source"] == "nrc_then_gemini" else (config["source"],)
        )
        for source in sources:
            for record in reversed(list(self._records.values())):
                if (
                    record.get("article_id") != article_id
                    or not record.get("whole")
                    or record.get("format") != "audio"
                ):
                    continue
                if record.get("source") != source:
                    continue
                if record.get("narration") != source_configuration(config, source):
                    continue
                artifact = self.get(record["artifact_id"])
                if artifact:
                    return artifact
        return None

    def _matching(self, identity: str) -> Json | None:
        for record in reversed(list(self._records.values())):
            if record.get("cache_identity") == identity:
                artifact = self.get(record["artifact_id"])
                if artifact:
                    return artifact
        return None

    @staticmethod
    def _native_identity(article: Json) -> str:
        audio = article.get("audio", {})
        return digest(
            {
                "article_id": article["article_id"],
                "text_version": article.get("version_id"),
                "source": "nrc",
                "url": audio.get("url"),
                "format": "mp3",
                "audio_version": audio.get("version_id"),
                "etag": audio.get("etag"),
                "last_modified": audio.get("last_modified"),
                "bytes": audio.get("bytes"),
                "duration_seconds": audio.get("duration_seconds"),
            }
        )

    @staticmethod
    def _generated_identity(article: Json, config: Json, selected: Json, plan: list[Json]) -> str:
        return digest(
            {
                "article_id": article["article_id"],
                "version_id": article["version_id"],
                "narration": config,
                "blocks": selected["blocks"],
                "whole": selected["whole"],
                "text_version": TEXT_VERSION,
                "chunking": CHUNK_VERSION,
                "chunks": plan,
                "format": {"container": "wav", "codec": "pcm_s16le", "rate": 24000, "channels": 1},
            }
        )

    async def prepare(
        self,
        article: Json,
        narration: Json | None = None,
        *,
        refresh: bool = False,
        extent: Json | str | None = None,
        local_only: bool = False,
    ) -> Json:
        config = configuration(narration)
        if local_only and refresh:
            raise Unavailable("not_offline_ready", network_allowed=False)
        async with self._lock:
            try:
                if config["source"] in {"nrc", "nrc_then_gemini"}:
                    native = self._matching(self._native_identity(article)) if not refresh else None
                    if extent not in (None, "whole"):
                        # Source text version is not a time map for prerecorded audio.
                        raise Unavailable("unaligned_audio", alternative="native_seconds_interval")
                    if native:
                        return native
                    audio = article.get("audio", {})
                    if audio.get("available") and audio.get("url") and not local_only:
                        entitlement = article.get("access", {}).get("entitlement")
                        if entitlement != "granted":
                            reason = (
                                "entitlement_denied"
                                if entitlement == "denied"
                                else "entitlement_unknown"
                            )
                            raise NRCError(
                                "nrc.access",
                                "Authorized access to this NRC recording has not been established.",
                                reason=reason,
                            )
                        return await self._native(article, refresh=refresh)
                    if config["source"] == "nrc":
                        raise Unavailable(
                            "not_offline_ready" if local_only else "native_audio_unavailable"
                        )
                generated_config = source_configuration(config, "gemini")
                selected = transcript(article, generated_config, extent)
                plan = chunks(selected)
                identity = self._generated_identity(article, generated_config, selected, plan)
                existing = self._matching(identity)
                if existing and not refresh:
                    return existing
                if local_only:
                    raise Unavailable("not_offline_ready")
                if not self._api_key:
                    raise _synthesis("key_missing")
                return await self._generate(
                    article, generated_config, selected, plan, identity, refresh
                )
            except OSError as error:
                raise storage_error(error) from error

    def _temporary(self) -> Path:
        directory = Path(tempfile.mkdtemp(prefix=".preparing-", dir=self.root))
        directory.chmod(0o700)
        return directory

    def _publish(self, directory: Path, record: Json, names: list[str]) -> Json:
        artifact_id = "artifact_" + uuid.uuid4().hex
        record.update(
            {
                "artifact_id": artifact_id,
                "manifest_version": 1,
                "complete": True,
                "created_at": _now(),
            }
        )
        file_rows: list[Json] = []
        for name in names:
            durable_file(directory / name)
            file_rows.append({"name": name, "fingerprint": fingerprint(directory / name)})
        record["files"] = file_rows
        record["stored_bytes"] = sum(row["fingerprint"]["size"] for row in file_rows)
        manifest = directory / "manifest.json"
        descriptor = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(record, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        manifest.chmod(0o400)
        checksum = directory / "manifest.sha256"
        descriptor = os.open(checksum, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(file_digest(manifest) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        checksum.chmod(0o400)
        durable_directory(directory)
        destination = self.root / artifact_id
        directory.rename(destination)
        destination.chmod(0o500)
        durable_directory(destination)
        durable_directory(self.root)
        self._records[artifact_id] = record
        self._metadata[artifact_id] = {
            "manifest.json": fingerprint(destination / "manifest.json"),
            "manifest.sha256": fingerprint(destination / "manifest.sha256"),
        }
        artifact = self.get(artifact_id)
        if artifact is None:
            raise NRCError(
                "nrc.storage",
                "Published artifact integrity could not be established.",
                reason="invalid_artifact",
            )
        return artifact

    @staticmethod
    def _provenance(article: Json) -> Json:
        return {
            "article_id": article["article_id"],
            "version_id": article.get("version_id"),
            "retrieved_at": article.get("retrieved_at"),
            "title": article.get("title"),
            "modified_at": article.get("modified_at"),
            "access": copy.deepcopy(article.get("access", {})),
        }

    async def _native(self, article: Json, *, refresh: bool) -> Json:
        directory = self._temporary()
        try:
            audio = article["audio"]
            path = directory / "audio.mp3"
            await self.source.download(audio["url"], path)
            expected = audio.get("duration_seconds")
            validation = await asyncio.to_thread(
                validate_audio, path, kind="mp3", expected_seconds=expected
            )
            if audio.get("bytes") is not None and validation["bytes"] != audio["bytes"]:
                raise NRCError(
                    "nrc.storage",
                    "Native audio length does not match its source.",
                    reason="invalid_artifact",
                )
            if audio.get("sha256") and validation["sha256"] != audio["sha256"]:
                raise NRCError(
                    "nrc.storage",
                    "Native audio integrity does not match its source.",
                    reason="invalid_artifact",
                )
            identity = self._native_identity(article)
            previous = self.find(article["article_id"], {"source": "nrc"})
            record: Json = {
                "article_id": article["article_id"],
                "version_id": article.get("version_id"),
                "source": "nrc",
                "narration": {"source": "nrc"},
                "text_profile": "native",
                "format": "audio",
                "container": "mp3",
                "whole": True,
                "alignment": [],
                "alignment_accuracy": "unaligned",
                "main_file": path.name,
                "cache_identity": identity,
                "provenance": self._provenance(article),
                "native_audio_identity": digest(audio),
                "native_version_id": audio.get("version_id"),
                "text_audio_alignment_verified": False,
                "transcript": None,
                "refresh": refresh,
                "source_configuration_changed": previous is None
                or previous.get("cache_identity") != identity,
                **validation,
            }
            return self._publish(directory, record, [path.name])
        finally:
            if directory.exists():
                shutil.rmtree(directory)

    async def _request(self, text: str, config: Json) -> Json:
        if not self._api_key:
            raise _synthesis("key_missing")
        content: Json = {"type": "text", "text": text}
        if STYLES[config["style"]]:
            content["annotations"] = [{"type": "speech_metadata", "style": STYLES[config["style"]]}]
        payload = {
            "model": MODEL,
            "input": [{"type": "user_input", "content": [content]}],
            "response_format": {"type": "audio", "mime_type": "audio/wav", "sample_rate": 24000},
            "generation_config": {"speech_config": [{"voice": config["voice"]}]},
        }
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(180, connect=30), follow_redirects=False
            )
        try:
            response = await self._client.post(
                _ENDPOINT,
                headers={"x-goog-api-key": self._api_key},
                json=payload,
            )
        except httpx.HTTPError as error:
            raise _synthesis("network") from error
        if response.status_code in {401, 403}:
            raise _synthesis("key_rejected")
        if response.status_code == 429:
            raise _synthesis("quota")
        if response.status_code == 404:
            raise _synthesis("model_unavailable")
        if response.status_code != 200:
            raise _synthesis("generation_failed")
        try:
            result = response.json()
        except ValueError as error:
            raise _synthesis("incomplete_output") from error
        if not isinstance(result, dict):
            raise _synthesis("incomplete_output")
        return cast(Json, result)

    @staticmethod
    def _audio_response(result: Json) -> tuple[bytes, Json]:
        if result.get("status") != "completed" or result.get("error"):
            raise _synthesis("incomplete_output")
        if result.get("model") not in {None, MODEL}:
            raise _synthesis("model_unavailable")
        audio: list[Json] = []
        try:
            for step in result.get("steps", []):
                if step.get("type") == "model_output":
                    if step.get("finish_reason") not in {None, "STOP", "stop", "completed"}:
                        raise _synthesis("incomplete_output")
                    audio.extend(
                        item for item in step.get("content", []) if item.get("type") == "audio"
                    )
            # Unary API's documented output is the last generated audio block,
            # not byte-concatenated independent WAV containers.
            if not audio or audio[-1].get("mime_type") not in {"audio/wav", "audio/x-wav"}:
                raise _synthesis("incomplete_output")
            data = base64.b64decode(audio[-1]["data"], validate=True)
            if not data:
                raise _synthesis("incomplete_output")
            usage = result.get("usage", {})
            if not isinstance(usage, dict):
                usage = {}
            return data, cast(Json, usage)
        except (KeyError, TypeError, AttributeError, ValueError, binascii.Error) as error:
            raise _synthesis("incomplete_output") from error

    async def _generate(
        self,
        article: Json,
        config: Json,
        selected: Json,
        plan: list[Json],
        identity: str,
        refresh: bool,
    ) -> Json:
        directory = self._temporary()
        completed: list[Json] = []
        alignment: list[Json] = []
        seconds = 0.0
        try:
            for chunk in plan:
                result = await self._request(chunk["text"], config)
                data, usage = self._audio_response(result)
                path = directory / f"chunk-{chunk['index']:04d}.wav"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                try:
                    validation = await asyncio.to_thread(validate_audio, path, kind="wav")
                except NRCError as error:
                    if error.reason == "invalid_artifact":
                        raise _synthesis("incomplete_output") from error
                    raise
                # 25 audio tokens/second; reject output at or beyond the model's
                # hard token ceiling even if a response labels itself completed.
                if validation["duration_seconds"] * 25 >= 16384:
                    raise _synthesis("incomplete_output")
                first = chunk["parts"][0]
                if first["start"] == 0:
                    alignment.append({"block_id": first["block_id"], "seconds": seconds})
                completed.append(
                    {
                        **chunk,
                        "file": path.name,
                        **validation,
                        "start_seconds": seconds,
                        "complete": True,
                        "interaction_id": result.get("id"),
                        "usage": usage,
                    }
                )
                seconds += validation["duration_seconds"]
            if not completed or len(completed) != len(plan):
                raise _synthesis("incomplete_output")
            combined = directory / "audio.wav"
            await asyncio.to_thread(
                combine_wav, [directory / chunk["file"] for chunk in completed], combined
            )
            validation = await asyncio.to_thread(
                validate_audio, combined, kind="wav", expected_seconds=seconds
            )
            previous = self.find(article["article_id"], config)
            record: Json = {
                "article_id": article["article_id"],
                "version_id": article["version_id"],
                "source": "gemini",
                "narration": config,
                "model": MODEL,
                "text_profile": config["text_profile"],
                "format": "audio",
                "container": "wav",
                "whole": selected["whole"],
                "main_file": combined.name,
                "cache_identity": identity,
                "alignment": alignment,
                "alignment_accuracy": "chunk_start_only",
                "chunks": completed,
                "chunking_version": CHUNK_VERSION,
                "required_chunk_count": len(plan),
                "transcript": selected,
                "included_blocks": [block["block_id"] for block in selected["blocks"]],
                "excluded_blocks": selected["excluded_blocks"],
                "provenance": self._provenance(article),
                "fidelity": {
                    "verified": False,
                    "limitation": "Complete response and full decode do not prove verbatim speech.",
                },
                "refresh": refresh,
                "source_configuration_changed": previous is None
                or previous.get("cache_identity") != identity,
                **validation,
            }
            return self._publish(
                directory, record, [chunk["file"] for chunk in completed] + [combined.name]
            )
        finally:
            if directory.exists():
                shutil.rmtree(directory)

    async def pdf(self, edition: Json, *, refresh: bool = False, local_only: bool = False) -> Json:
        resource_key = "article_id" if edition.get("article_id") else "edition_date"
        resource_id = edition.get(resource_key)
        if not resource_id:
            raise NRCError("nrc.argument", "PDF export requires an article or edition identity.")
        if local_only and refresh:
            raise Unavailable("not_offline_ready")
        async with self._lock:
            if local_only:
                for record in reversed(list(self._records.values())):
                    if record.get("format") == "pdf" and record.get(resource_key) == resource_id:
                        artifact = self.get(record["artifact_id"])
                        if artifact:
                            return artifact
            identity = digest(
                {
                    "format": "pdf",
                    resource_key: resource_id,
                    "url": edition.get("pdf_url"),
                    "version_id": edition.get("version_id"),
                    "etag": edition.get("pdf_etag"),
                }
            )
            cached = self._matching(identity)
            if cached and not refresh:
                return cached
            if local_only:
                raise Unavailable("not_offline_ready")
            if not edition.get("pdf_url"):
                raise Unavailable("pdf_export_unavailable")
            if (
                resource_key == "article_id"
                and edition.get("access", {}).get("entitlement") != "granted"
            ):
                raise NRCError(
                    "nrc.access",
                    "Article PDF access has not been granted.",
                    reason="entitlement_unknown",
                )
            directory = self._temporary()
            try:
                path = directory / (
                    "article.pdf" if resource_key == "article_id" else "edition.pdf"
                )
                await self.source.download(edition["pdf_url"], path)
                validation = await asyncio.to_thread(validate_pdf, path)
                record: Json = {
                    resource_key: resource_id,
                    "source": "nrc",
                    "format": "pdf",
                    "whole": True,
                    "main_file": path.name,
                    "cache_identity": identity,
                    "version_id": edition.get("version_id"),
                    "provenance": {
                        resource_key: resource_id,
                        "title": edition.get("title", "NRC"),
                        "source_identity": digest(edition.get("pdf_url")),
                        "retrieved_at": _now(),
                    },
                    "refresh": refresh,
                    **validation,
                }
                return self._publish(directory, record, [path.name])
            except OSError as error:
                raise storage_error(error) from error
            finally:
                if directory.exists():
                    shutil.rmtree(directory)

    async def estimate(self, article: Json, narration: Json) -> Json:
        config = configuration(narration)
        if config["source"] == "nrc":
            raise NRCError(
                "nrc.argument",
                "Synthesis estimates require Gemini or explicit NRC-then-Gemini narration.",
            )
        generated_config = source_configuration(config, "gemini")
        selected = transcript(article, generated_config)
        plan = chunks(selected)
        generated_identity = self._generated_identity(article, generated_config, selected, plan)
        generated = self._matching(generated_identity)
        native = (
            self._matching(self._native_identity(article))
            if config["source"] == "nrc_then_gemini"
            else None
        )
        audio = article.get("audio", {})
        native_available = config["source"] == "nrc_then_gemini" and bool(
            audio.get("available") and audio.get("url")
        )
        cached = native if native_available else native or generated
        words = len(selected["text"].split())
        characters = len(selected["text"])
        input_low = math.ceil(characters / 5)
        input_high = len(selected["text"].encode())
        seconds_low, seconds_high = words / 180 * 60, words / 100 * 60
        today = date.today()
        text_rate, audio_rate = (0.5, 9.0) if today <= date(2026, 12, 31) else (1.0, 18.0)
        generation_needed = not cached and not native_available
        cost_low = (input_low * text_rate + seconds_low * 25 * audio_rate) / 1_000_000
        cost_high = (input_high * text_rate + seconds_high * 25 * audio_rate) / 1_000_000
        return {
            "article_id": article["article_id"],
            "version_id": article["version_id"],
            "narration": config,
            "model": MODEL,
            "cache_hit": bool(cached),
            "cache_artifact_id": cached["artifact_id"] if cached else None,
            "cache_identity": generated_identity,
            "generation_required": generation_needed,
            "native_available": native_available,
            "ready": bool(cached),
            "chunks": len(plan),
            "characters": characters,
            "words": words,
            "input_tokens": {"minimum": input_low, "maximum": input_high, "exact": False},
            "duration_seconds": {
                "minimum": seconds_low,
                "maximum": seconds_high,
                "measured": False,
            },
            "cost": {
                "currency": "USD",
                "minimum": cost_low if generation_needed else 0,
                "maximum": cost_high if generation_needed else 0,
                "estimated": True,
            },
            "pricing": {
                "source": "https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash-tts",
                "as_of": "2026-10-19",
                "estimate_date": today.isoformat(),
                "tariff_effective": "Through 2026-12-31"
                if today <= date(2026, 12, 31)
                else "2027-01-01 onward per published schedule",
                "text_input_usd_per_million": text_rate,
                "audio_output_usd_per_million": audio_rate,
            },
            "assumptions": [
                "Heuristic 100–180 spoken words/minute; duration and tokens are not measured.",
                "Input range uses characters/5 through UTF-8 byte count; no tokenizer request was made.",
                "Audio output uses the published 25 tokens/second conversion.",
                "Standard paid tariff; free quota, taxes, storage, network and failed/partial charges excluded.",
                "Active account quota and tariff were not queried; no synthesis request was made.",
            ],
            "excluded_blocks": selected["excluded_blocks"],
            "network_requests": 0,
        }

    def delete(self, artifact_id: str) -> bool:
        record = self._records.get(artifact_id)
        if record is None:
            return False
        try:
            directory = self.root / artifact_id
            if directory.exists():
                directory.chmod(0o700)
                shutil.rmtree(directory)
                durable_directory(self.root)
            del self._records[artifact_id]
            self._metadata.pop(artifact_id, None)
            return True
        except OSError as error:
            raise storage_error(error) from error

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
