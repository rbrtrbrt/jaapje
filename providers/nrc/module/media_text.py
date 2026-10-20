"""Deterministic, versioned transcript selection and conservative TTS chunking."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .contracts import Json, NRCError, Unavailable

MODEL = "gemini-3.8-flash-tts"
TEXT_VERSION = "editorial-v1"
CHUNK_VERSION = "utf8-3000-chars-1000-words-240-v1"
MAX_CHUNK_BYTES = 3000
MAX_CHUNK_WORDS = 240
# UTF-8 bytes conservatively bound input tokens. Independent character and word
# ceilings leave output headroom even for slowly spelled numbers/long words:
# 1,000 characters at 0.5 seconds each is 12,500 audio tokens, below 16,384.
# This is a planning assumption, not proof of spoken fidelity/completion.
MAX_CHUNK_CHARACTERS = 1000
VOICES = frozenset(
    [
        "Zephyr",
        "Puck",
        "Charon",
        "Kore",
        "Fenrir",
        "Leda",
        "Orus",
        "Aoede",
        "Callirrhoe",
        "Autonoe",
        "Enceladus",
        "Iapetus",
        "Umbriel",
        "Algieba",
        "Despina",
        "Erinome",
        "Algenib",
        "Rasalgethi",
        "Laomedeia",
        "Achernar",
        "Alnilam",
        "Schedar",
        "Gacrux",
        "Pulcherrima",
        "Achird",
        "Zubenelgenubi",
        "Vindemiatrix",
        "Sadachbia",
        "Sadaltager",
        "Sulafat",
    ]
)
STYLES = {"neutral": "", "calm": "calm and measured", "clear": "clear and articulate"}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def configuration(narration: Json | None) -> Json:
    supplied = narration or {"source": "nrc"}
    source = supplied.get("source", "nrc")
    if source not in {"nrc", "gemini", "nrc_then_gemini"}:
        raise NRCError("nrc.argument", "Unknown narration source.")
    if set(supplied) - {"source", "model", "voice", "style", "text_profile"}:
        raise NRCError("nrc.argument", "Unknown narration configuration.")
    profile = supplied.get("text_profile", "editorial")
    if source == "nrc":
        if any(key in supplied for key in ("model", "voice", "style")) or profile != "editorial":
            raise NRCError("nrc.argument", "NRC recordings do not accept synthesis options.")
        return {"source": "nrc"}
    if supplied.get("model", MODEL) != MODEL:
        raise NRCError("nrc.argument", "Only gemini-3.8-flash-tts is configured.")
    voice = supplied.get("voice", "Kore")
    style = supplied.get("style", "neutral")
    if voice not in VOICES or style not in STYLES:
        raise NRCError("nrc.argument", "The requested voice or style is not configured.")
    if profile not in {"editorial", "editorial_without_lead", "editorial_with_captions"}:
        raise NRCError("nrc.argument", "Unknown editorial text profile.")
    if source == "nrc_then_gemini" and profile != "editorial":
        raise Unavailable("narration_profile_requires_choice", sources=["nrc", "gemini"])
    return {
        "source": source,
        "model": MODEL,
        "voice": voice,
        "style": style,
        "text_profile": profile,
    }


def source_configuration(config: Json, source: str) -> Json:
    if source == "nrc":
        return {"source": "nrc"}
    return {**config, "source": "gemini"}


def transcript(article: Json, config: Json, extent: Json | str | None = None) -> Json:
    access = article.get("access", {})
    if not access.get("complete") or access.get("text") != "full":
        raise Unavailable("complete_text_unavailable", article_id=article.get("article_id"))
    if access.get("entitlement") != "granted":
        raise Unavailable("entitlement_unknown")
    body: list[Json] = article.get("blocks", [])
    editorial = {"paragraph", "heading", "list_item"}
    if not any(block.get("kind") in editorial and block.get("text", "").strip() for block in body):
        raise Unavailable("no_editorial_text")
    profile = config["text_profile"]
    selected: list[Json] = []
    excluded: list[Json] = []

    def add(block_id: str, kind: str, text: str) -> None:
        if text.strip():
            selected.append({"block_id": block_id, "kind": kind, "text": text})

    add("@headline", "headline", article.get("title", ""))
    authors: list[str] = article.get("authors", [])
    add("@byline", "byline", ", ".join(authors))
    lead = article.get("lead", "")
    normalized_lead = " ".join(lead.split()).casefold()
    repeated_lead = bool(normalized_lead) and any(
        " ".join(block.get("text", "").split()).casefold() == normalized_lead
        for block in body
        if block.get("kind") in editorial
    )
    if profile != "editorial_without_lead" and not repeated_lead:
        add("@lead", "lead", lead)
    elif lead:
        excluded.append(
            {"block_id": "@lead", "reason": "duplicate" if repeated_lead else "profile"}
        )
    for block in body:
        kind = block.get("kind")
        if kind in editorial or (kind == "caption" and profile == "editorial_with_captions"):
            add(block["block_id"], kind, block.get("text", ""))
        else:
            excluded.append({"block_id": block.get("block_id"), "reason": "non_editorial"})
    whole = extent is None or extent == "whole"
    if not whole:
        if not isinstance(extent, dict) or extent.get("version_id") != article.get("version_id"):
            raise NRCError("nrc.argument", "Excerpt requires the matching content version.")
        ids: list[str] = extent.get("block_ids", [])
        selected_ids = {block["block_id"] for block in selected}
        if not ids or len(ids) != len(set(ids)) or not set(ids) <= selected_ids:
            raise NRCError(
                "nrc.argument", "Excerpt contains missing, duplicate or excluded blocks."
            )
        for block in selected:
            if block["block_id"] not in ids:
                excluded.append({"block_id": block["block_id"], "reason": "outside_extent"})
        selected = [block for block in selected if block["block_id"] in ids]
    # The 3.8 transcript itself interprets angle-bracket vocal tags. There is no
    # documented literal escape: refuse ambiguous text rather than edit the copy
    # or let article markup become performance instructions.
    if any(re.search(r"<[^>]*>", block["text"]) for block in selected):
        raise Unavailable("literal_vocal_markup_unsupported")
    return {
        "blocks": selected,
        "excluded_blocks": excluded,
        "text": "\n\n".join(block["text"] for block in selected),
        "whole": whole,
        "text_version": TEXT_VERSION,
    }


def _fits(text: str) -> bool:
    return (
        len(text.encode()) <= MAX_CHUNK_BYTES
        and len(text.split()) <= MAX_CHUNK_WORDS
        and len(text) <= MAX_CHUNK_CHARACTERS
    )


def _pieces(text: str) -> list[str]:
    """Split without losing any source character, preferring sentence/word boundaries."""
    pieces: list[str] = []
    remaining = text
    while not _fits(remaining):
        end = 0
        word_count = 0
        byte_count = 0
        in_word = False
        for index, character in enumerate(remaining):
            if not character.isspace() and not in_word:
                word_count += 1
            in_word = not character.isspace()
            byte_count += len(character.encode())
            if (
                byte_count > MAX_CHUNK_BYTES
                or word_count > MAX_CHUNK_WORDS
                or index >= MAX_CHUNK_CHARACTERS
            ):
                break
            end = index + 1
        prefix = remaining[:end]
        sentence_ends = list(re.finditer(r"[.!?][\s]+", prefix))
        if sentence_ends:
            end = sentence_ends[-1].end()
        else:
            spaces = list(re.finditer(r"\s+", prefix))
            if spaces:
                end = spaces[-1].end()
        pieces.append(remaining[:end])
        remaining = remaining[end:]
    if remaining:
        pieces.append(remaining)
    return pieces


def chunks(selected: Json) -> list[Json]:
    result: list[Json] = []
    current: Json | None = None
    for block in selected["blocks"]:
        offset = 0
        for piece in _pieces(block["text"]):
            separator = "\n\n" if current and offset == 0 else ""
            candidate = (current["text"] + separator + piece) if current else piece
            if current and not _fits(candidate):
                result.append(current)
                current = None
            if current is None:
                current = {"text": piece, "parts": []}
            else:
                current["text"] += separator + piece
            current["parts"].append(
                {"block_id": block["block_id"], "start": offset, "end": offset + len(piece)}
            )
            offset += len(piece)
    if current:
        result.append(current)
    for index, chunk in enumerate(result):
        chunk["index"] = index
        chunk["text_sha256"] = hashlib.sha256(chunk["text"].encode()).hexdigest()
    return result
