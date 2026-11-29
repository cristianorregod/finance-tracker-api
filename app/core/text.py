"""Forgiving text comparison: case-, accent- and punctuation-insensitive."""

import re
import unicodedata

_NOT_WORD = re.compile(r"[^0-9a-z]+")


def fold(text: str) -> str:
    """Lowercase, without accents and with single spaces: ``"Café  Ñandú"`` → ``"cafe nandu"``.

    Same rule as the app's ``normalizeText`` (plus whitespace collapsing).
    """
    decomposed = unicodedata.normalize("NFD", text.casefold())
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(stripped.split())


def words(text: str) -> list[str]:
    """The folded words of ``text``, with any punctuation as a separator:
    ``"Débito-1234."`` → ``["debito", "1234"]``."""
    return _NOT_WORD.sub(" ", fold(text)).split()
