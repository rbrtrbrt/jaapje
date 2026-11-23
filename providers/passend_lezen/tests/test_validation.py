"""Canonical validation of the eight tools and their Gemini declaration projection."""

import json
from pathlib import Path

import pytest
from google.genai import types

from providers.passend_lezen.module.contracts import TOOLS, PLError
from providers.passend_lezen.module.validation import (
    declarations,
    is_valid,
    projected_parameters,
    validate,
)

EXAMPLES = json.loads(
    (Path(__file__).parents[1] / "spec/tool-calling-examples.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("example", EXAMPLES["valid_calls"], ids=lambda e: e["name"])
def test_every_published_valid_example_is_accepted(example):
    call = example["call"]
    assert validate(call["tool"], call["arguments"]) == call["arguments"]


@pytest.mark.parametrize("example", EXAMPLES["invalid_calls"], ids=lambda e: e["name"])
def test_every_published_invalid_example_is_rejected_as_invalid_arguments(example):
    call = example["call"]
    with pytest.raises(PLError) as caught:
        validate(call["tool"], call["arguments"])
    assert caught.value.code == "invalid_arguments"


def test_published_smoke_counts_are_114_valid_and_55_invalid():
    valid = [e for e in EXAMPLES["valid_calls"] if is_valid(e["call"]["tool"], e["call"]["arguments"])]
    invalid = [
        e for e in EXAMPLES["invalid_calls"] if not is_valid(e["call"]["tool"], e["call"]["arguments"])
    ]
    assert (len(valid), len(invalid)) == (114, 55)


def _latest(edition):
    return {
        "target": {
            "query": {
                "kind": "newspapers",
                "collection": "editions",
                "unit": "edition",
                "publications": ["Trouw"],
                "format": "ekt",
                "edition": edition,
            }
        },
        "mode": "play",
    }


def test_exact_dates_out_of_source_order_are_rejected_semantically():
    args = _latest({"mode": "exact", "dates": ["2026-11-02", "2026-11-01"]})
    with pytest.raises(PLError, match="oplopend"):
        validate("pl_listen", args)


def test_reversed_date_range_is_rejected_semantically():
    args = _latest({"mode": "range", "from": "2026-11-05", "through": "2026-11-01"})
    with pytest.raises(PLError, match="begindatum"):
        validate("pl_listen", args)


def test_inverted_publication_year_and_duration_bounds_inside_a_sequence_are_rejected():
    query = {
        "kind": "books",
        "collection": "catalogue",
        "filters": {"publication_year": {"min": 2020, "max": 2010}},
    }
    with pytest.raises(PLError):
        validate("pl_browse", {"action": "show", "target": {"sequence": [{"query": query}]}})
    query["filters"] = {"duration": {"min_source_seconds": 10, "max_source_seconds": 5}}
    with pytest.raises(PLError):
        validate("pl_browse", {"action": "show", "target": {"query": query}})


def test_non_finite_numbers_and_unknown_tools_are_rejected():
    with pytest.raises(PLError):
        validate("pl_control", {"command": "seek", "relative_seconds": float("nan")})
    with pytest.raises(PLError):
        validate("pl_download", {})
    with pytest.raises(PLError):
        validate("pl_status", ["not", "an", "object"])


def test_declarations_cover_exactly_the_eight_tools_as_blocking_objects():
    decls = declarations()
    assert [d.name for d in decls] == list(TOOLS)
    assert all(d.behavior == types.Behavior.BLOCKING for d in decls)
    assert all(d.parameters is not None and d.parameters.type == types.Type.OBJECT for d in decls)


def test_projection_is_wider_than_canonical_but_never_relaxes_local_validation():
    control = projected_parameters("pl_control")
    # The flattened declaration exposes every command's fields side by side …
    assert {"command", "speed", "clear_queue", "job_id", "scope"} <= set(control["properties"])
    assert control["required"] == ["command"]
    # … but the canonical validator still rejects fields that do not belong to the command.
    with pytest.raises(PLError):
        validate("pl_control", {"command": "pause", "speed": 1.5})


def test_projection_has_no_unsupported_combinators_and_keeps_enums():
    for tool in TOOLS:
        dumped = json.dumps(projected_parameters(tool))
        for keyword in ('"oneOf"', '"anyOf"', '"allOf"', '"if"', '"not"', '"$ref"', '"const"'):
            assert keyword not in dumped, (tool, keyword)
    listen = projected_parameters("pl_listen")
    assert listen["properties"]["mode"]["enum"] == ["play", "append", "next", "sample"]
    assert "confirmation_id" in listen["properties"]
    assert "required" not in listen  # confirmation-only form has no target/mode
