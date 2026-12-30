"""Repairs names that a source publishes with broken characters."""

import html
import re

# Encodings in which sources have wrongly read UTF-8, with the characters that the first byte of a letter or sign
# became. Without one of them a text is left alone: a correct "’é" would otherwise be read as an Armenian letter.
_WRONG_ENCODINGS = (("mac_roman", "√¬‚"), ("latin-1", "ÃÂ"), ("cp1252", "ÃÂ"))
_MAX_ROUNDS = 3
"""Some names went through the wrong encoding twice."""
_CHARACTER_REFERENCE = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def repaired(text: str) -> str:
    """The text with misread UTF-8 and HTML character references undone, as far as that is certain.

    Misread text is repaired only if all of it is valid UTF-8 again. Characters that the source has already
    replaced by U+FFFD are lost and stay.
    """
    for _ in range(_MAX_ROUNDS):
        better = _read_correctly(text)
        if better is None:
            break
        text = better
    return _CHARACTER_REFERENCE.sub(lambda match: html.unescape(match[0]), text)


def _read_correctly(text: str) -> str | None:
    for encoding, signs in _WRONG_ENCODINGS:
        if any(sign in text for sign in signs):
            try:
                return text.encode(encoding).decode("utf-8")
            except UnicodeError:
                continue
    return None
