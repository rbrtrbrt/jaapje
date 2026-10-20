"""Physical-line administrator edits, without round-tripping Markdown."""

import re
from difflib import SequenceMatcher

from ._markdown import line_prefix

_MARKER = re.compile(r"!!!|xxx(?![0-9a-z])", re.IGNORECASE)


def _lines(text: str) -> list[str]:
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _body(line: str) -> str:
    return line.removesuffix("\n").removesuffix("\r")


def mark_line(line: str, action: str) -> str:
    """Splice marker characters only; whitespace, prose and metadata stay exact."""
    prefix = line_prefix(_body(line))
    spans = list(_MARKER.finditer(line, prefix.body, prefix.text))
    if action == "restore":
        for match in reversed(spans):
            if match.group().lower() == "xxx":
                line = line[: match.start()] + line[match.end() :]
        return line
    if prefix.marker == "rejected":
        return line
    return line[: prefix.body] + "xxx " + line[prefix.body :]


def mark_changed(previous: str, submitted: str) -> str:
    """Keep unchanged physical lines byte-for-byte, including their terminators.

    Browsers normalize textarea line endings. Match logical content instead;
    changed/new nonblank lines get !!! after their nested structural prefix.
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
    for kind, first, last, start, end in matcher.get_opcodes():
        if kind == "equal":
            for index, line in enumerate(old[first:last], start=start):
                if not line.endswith("\n") and index < len(new) - 1:
                    line += "\r\n" if new[index].endswith("\r\n") else "\n"
                result.append(line)
            continue
        for index, line in enumerate(new[start:end]):
            prefix = line_prefix(_body(line))
            prior = old[first + index] if first + index < last else ""
            if line.endswith("\n"):
                ending = (
                    "\r\n" if prior.endswith("\r\n") else "\n" if prior.endswith("\n") else newline
                )
                line = _body(line) + ending
            if line_prefix(_body(prior)).marker == "rejected" and prefix.marker != "rejected":
                line = mark_line(line, "reject")
                prefix = line_prefix(_body(line))
            if _body(line).strip() and "!!!" not in prefix.markers:
                line = line[: prefix.body] + "!!! " + line[prefix.body :]
            result.append(line)
    return "".join(result)
