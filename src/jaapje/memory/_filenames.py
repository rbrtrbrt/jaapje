"""Reversible filename fields and exact identity matching for memory domains.

Each domain supplies its actual delimiters. Only those escapes are decoded;
other percent text in caregiver-created filenames stays literal. Decoding is
one pass, so an encoded percent cannot become a second escape.
"""

import re
import unicodedata

_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")


def identity_key(text: str) -> str:
    """NFC, case-folded, whitespace-collapsed identity; never fuzzy matching."""
    folded = unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())
    return " ".join(folded.split())


def encode_field(text: str, *, reserved: str, leading: bool = False) -> str:
    """Encode ASCII delimiters and, for leading fields, hiding punctuation."""
    return "".join(
        f"%{ord(char):02X}"
        if char in reserved or (leading and index == 0 and char in ".#")
        else char
        for index, char in enumerate(text)
    )


def decode_field(text: str, *, reserved: str, leading: bool = False) -> str:
    """Reverse only domain escapes; preserve unrelated or malformed percent text."""

    def decode(match: re.Match[str]) -> str:
        char = chr(int(match[1], 16))
        if char in reserved or (leading and match.start() == 0 and char in ".#"):
            return char
        return match[0]

    return _ESCAPE.sub(decode, text)
