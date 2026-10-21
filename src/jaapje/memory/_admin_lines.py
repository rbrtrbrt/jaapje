"""Physical-line administrator edits, without round-tripping Markdown."""

import re
from difflib import SequenceMatcher

from ._habits import HabitLine, parse_topic
from ._markdown import line_prefix

_MARKER = re.compile(r"!!!|xxx(?![0-9a-z])|\?\?\?|~~~", re.IGNORECASE)
_REVIEW = frozenset({"???", "~~~"})


def _lines(text: str) -> list[str]:
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _body(line: str) -> str:
    return line.removesuffix("\n").removesuffix("\r")


def awaits_review(line: str) -> bool:
    """A ``???`` proposal or ``~~~`` tentative line the administrator may accept."""
    return bool(line_prefix(_body(line)).markers & _REVIEW)


def mark_line(line: str, action: str) -> str:
    """Splice marker characters only; whitespace, prose and metadata stay exact.

    ``accept`` deletes ``???`` and ``~~~``; ``reject`` replaces ``???`` by
    ``xxx`` (or inserts ``xxx``); ``restore`` deletes ``xxx``."""
    prefix = line_prefix(_body(line))
    spans = list(_MARKER.finditer(line, prefix.body, prefix.text))
    if action in {"restore", "accept"}:
        removed = {"xxx"} if action == "restore" else _REVIEW
        for match in reversed(spans):
            if match.group().lower() in removed:
                line = line[: match.start()] + line[match.end() :]
        return line
    if prefix.marker == "rejected":
        return line
    if proposal := next((match for match in spans if match.group() == "???"), None):
        return line[: proposal.start()] + "xxx" + line[proposal.end() :]
    return line[: prefix.body] + "xxx " + line[prefix.body :]


def _accepted_or_rejected(prior: str, line: str) -> bool:
    """The edit only deleted ``???``/``~~~`` (accept), possibly adding ``xxx``
    (reject): a review decision, not an administrator rewrite."""
    old, new = line_prefix(prior), line_prefix(line)
    removed, added = old.markers - new.markers, new.markers - old.markers
    return (
        bool(removed)
        and removed <= _REVIEW
        and added <= {"xxx"}
        and prior[: old.body].rstrip() == line[: new.body].rstrip()
        and prior[old.text :] == line[new.text :]
    )


def _corresponding(
    old: list[HabitLine],
    new: list[HabitLine],
    *,
    identities_only: bool = False,
) -> dict[int, int]:
    """Match identities first, then unambiguous prose edits, never positions.

    A multi-line replacement can contain insertions or reordered habits. Stable
    IDs disambiguate even complete rewrites; without one, only a unique best
    textual match (or a single remaining edit) can inherit rejection.
    """
    pairs: dict[int, int] = {}
    remaining_old = set(range(len(old)))
    remaining_new = set(range(len(new)))
    for index, line in enumerate(new):
        if line.metadata is None:
            continue
        matches = [
            prior
            for prior in remaining_old
            if (metadata := old[prior].metadata) is not None
            and metadata.habit_id == line.metadata.habit_id
        ]
        if (
            len(matches) == 1
            and sum(
                item.metadata is not None and item.metadata.habit_id == line.metadata.habit_id
                for item in new
            )
            == 1
        ):
            pairs[index] = matches[0]
            remaining_old.remove(matches[0])
            remaining_new.remove(index)
    if identities_only:
        return pairs

    # Explicit submitted rejections claim their predecessor before unmarked
    # insertions can do so. Never infer correspondence between different IDs.
    for rejected in (True, False):
        scores = {
            (prior, index): SequenceMatcher(
                None,
                old[prior].normalized,
                new[index].normalized,
                autojunk=False,
            ).ratio()
            for prior in remaining_old
            for index in remaining_new
            if old[prior].metadata is None
            and new[index].metadata is None
            and (new[index].marker == "rejected") == rejected
            and (not rejected or old[prior].marker == "rejected")
        }
        for (prior, index), score in sorted(scores.items(), key=lambda item: -item[1]):
            if prior not in remaining_old or index not in remaining_new:
                continue
            explicit_pair = rejected and len(scores) == 1
            if (score < 0.4 and not explicit_pair) or any(
                other_score >= score and (other_prior == prior or other_index == index)
                for (other_prior, other_index), other_score in scores.items()
                if (other_prior, other_index) != (prior, index)
                and other_prior in remaining_old
                and other_index in remaining_new
            ):
                continue
            pairs[index] = prior
            remaining_old.remove(prior)
            remaining_new.remove(index)
    if len(remaining_old) == len(remaining_new) == 1:
        prior, index = next(iter(remaining_old)), next(iter(remaining_new))
        if old[prior].metadata is None and new[index].metadata is None:
            pairs[index] = prior
    return pairs


def mark_changed(previous: str, submitted: str) -> str:
    """Keep unchanged physical lines byte-for-byte, including their terminators.

    Browsers normalize textarea line endings. Match logical content instead;
    changed/new nonblank lines get !!! after their nested structural prefix,
    except a review decision: deleting ``???``/``~~~`` (accept), optionally
    adding ``xxx`` (reject), with prose and structure unchanged.
    A changed rejected line stays rejected even if its marker was removed.
    """
    old, new = _lines(previous), _lines(submitted)
    newline = "\r\n" if "\r\n" in previous else "\n"
    result: list[str] = []
    matcher = SequenceMatcher(
        None,
        [_body(line) for line in old],
        [_body(line) for line in new],
        autojunk=False,
    )
    parsed_old, parsed_new = list(parse_topic(previous)), list(parse_topic(submitted))
    identities = _corresponding(parsed_old, parsed_new, identities_only=True)
    for kind, first, last, start, end in matcher.get_opcodes():
        if kind == "equal":
            for index, line in enumerate(old[first:last], start=start):
                if not line.endswith("\n") and index < len(new) - 1:
                    line += "\r\n" if new[index].endswith("\r\n") else "\n"
                result.append(line)
            continue
        # Limit prose matching to the replacement block; stable IDs also match
        # moved lines outside it. Equal lines retain their exact original bytes.
        local = _corresponding(parsed_old[first:last], parsed_new[start:end])
        for index, line in enumerate(new[start:end], start=start):
            prefix = line_prefix(_body(line))
            prior_index = identities.get(index)
            if prior_index is None and index - start in local:
                prior_index = first + local[index - start]
            prior = old[prior_index] if prior_index is not None else ""
            if line.endswith("\n"):
                ending = (
                    "\r\n" if prior.endswith("\r\n") else "\n" if prior.endswith("\n") else newline
                )
                line = _body(line) + ending
            if line_prefix(_body(prior)).marker == "rejected" and prefix.marker != "rejected":
                line = mark_line(line, "reject")
                prefix = line_prefix(_body(line))
            if (
                _body(line).strip()
                and "!!!" not in prefix.markers
                and not _accepted_or_rejected(_body(prior), _body(line))
            ):
                line = line[: prefix.body] + "!!! " + line[prefix.body :]
            result.append(line)
    return "".join(result)
