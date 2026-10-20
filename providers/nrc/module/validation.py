"""Canonical structural validation plus action-dependent semantic constraints."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Never, cast

from jsonschema import Draft202012Validator, FormatChecker

from .contracts import Json, NRCError

SCHEMA = json.loads((Path(__file__).parents[1] / "spec/tool-calling-schema.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
TOOLS = tuple(name for name in SCHEMA["$defs"] if name.startswith("nrc_"))


def invalid(message: str) -> Never:
    raise NRCError("nrc.argument", message)


def _finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(v) for v in cast(dict[str, Any], value).values())
    if isinstance(value, list):
        return all(_finite(v) for v in cast(list[Any], value))
    return True


def validate(name: str, args: Json) -> None:
    if (
        name not in TOOLS
        or not _finite(args)
        or not VALIDATOR.is_valid({"tool": name, "arguments": args})
    ):
        invalid("Ongeldige NRC-opdracht; gebruik de gedeclareerde velden en geldige waarden.")
    narration = args.get("narration", {})
    if narration.get("source") == "nrc" and set(narration) - {"source"}:
        invalid("NRC-opnamen accepteren geen Gemini-stem, model, stijl of tekstprofiel.")
    if (
        narration.get("source") == "nrc_then_gemini"
        and narration.get("text_profile", "editorial") != "editorial"
    ):
        invalid("Een afwijkend tekstprofiel kan niet voor de NRC-opname worden gegarandeerd.")
    query = args.get("target", {}).get("query", {})
    edition = query.get("edition", {})
    if edition.get("mode") == "range" and edition["from"] > edition["through"]:
        invalid("De begindatum moet op of voor de einddatum liggen.")
    duration = query.get("filters", {}).get("duration")
    if duration is not None:
        if not ({"min_seconds", "max_seconds"} & duration.keys()):
            invalid("Een duurfilter vereist een onder- of bovengrens.")
        if duration.get("min_seconds", 0) > duration.get("max_seconds", float("inf")):
            invalid("De minimale duur mag niet groter zijn dan de maximale duur.")
    if query.get("order") == "relevance" and not query.get("filters", {}).get("text"):
        invalid("Relevantievolgorde vereist een tekstzoekvraag.")
    if name == "nrc_browse" and args.get("exclude_article_ids") and not args.get("list_id"):
        invalid("Een presentatiemasker vereist een bestaande keuzelijst.")
    if name == "nrc_inspect" and "question" in args and "evidence" not in args["include"]:
        invalid("Een vraag als zoekhulp vereist include=evidence.")
    if name == "nrc_control":
        command = args["command"]
        control_fields: dict[str, set[str]] = {
            "pause": set(),
            "stop": set(),
            "restart": set(),
            "skip": set(),
            "clear_queue": set(),
            "resume": {"position"},
            "seek": {"position", "relative_seconds", "structure"},
            "replay": {"replay_seconds"},
            "settings": {"speed", "speed_delta", "volume", "volume_delta", "after_article", "skip"},
            "timer": {"timer", "clear_timer"},
            "remove": {"queue_item_ids"},
            "cancel_job": {"job_id"},
        }
        fields = control_fields[command]
        if args.keys() - fields - {"command", "expected_playback_revision"}:
            invalid("Dit veld is niet van toepassing op deze afspeelopdracht.")
        if command == "seek" and len(fields & args.keys()) != 1:
            invalid("Zoeken vereist precies één tijd, positie of structuurstap.")
        if (
            command == "resume"
            and "position" in args
            and args["position"] != {"kind": "interruption"}
        ):
            invalid("Hervatten accepteert alleen de expliciete onderbrekingspositie.")
        if command == "timer" and (
            len(fields & args.keys()) != 1 or args.get("clear_timer") is False
        ):
            invalid("Geef precies één timer of clear_timer=true.")
        if command == "settings" and (
            not fields & args.keys()
            or {"speed", "speed_delta"} <= args.keys()
            or {"volume", "volume_delta"} <= args.keys()
        ):
            invalid("Geef instellingen zonder absolute en relatieve waarde te combineren.")
        if command == "remove" and "queue_item_ids" not in args:
            invalid("Verwijderen vereist stabiele wachtrij-item-ID's.")
        if command == "cancel_job" and "job_id" not in args:
            invalid("Annuleren vereist een opdracht-ID.")
    if name == "nrc_library":
        action = args["action"]
        common = {"action", "target", "format", "narration", "extent", "access"}
        allowed = (
            common
            if action in {"prepare", "refresh"}
            else {
                "estimate": {"action", "target", "narration", "format", "access"},
                "delete": {
                    "action",
                    "target",
                    "artifact_ids",
                    "format",
                    "narration",
                    "confirmation_id",
                    "access",
                },
                "compare_excerpt": {"action", "target", "extent", "narration", "access"},
                "check_fidelity": {"action", "artifact_ids", "access"},
            }[action]
        )
        if args.keys() - allowed:
            invalid("Dit veld is niet van toepassing op deze bibliotheekopdracht.")
        if action == "check_fidelity":
            if not args.get("artifact_ids"):
                invalid("Getrouwheidscontrole vereist expliciete audio-ID's.")
        elif action == "delete":
            if ("target" in args) == ("artifact_ids" in args):
                invalid("Verwijderen vereist één doel of expliciete audio-ID's.")
        elif "target" not in args:
            invalid("Deze bibliotheekopdracht vereist een doel.")
        if args.get("format") == "pdf" and (
            "narration" in args or args.get("extent", "whole") != "whole"
        ):
            invalid("PDF-export accepteert geen verteller of tekstfragment.")
        if action == "estimate" and (
            args.get("format", "audio") != "audio"
            or narration.get("source") not in {"gemini", "nrc_then_gemini"}
        ):
            invalid("Een Gemini-schatting vereist expliciet Gemini of toegestane terugval.")
        if action == "compare_excerpt" and not isinstance(args.get("extent"), dict):
            invalid("Een vergelijking vereist expliciete versiegebonden tekstblokken.")
        if args.get("access") == "local_only" and action == "refresh":
            invalid("Actualiseren vereist expliciet online toegang.")
