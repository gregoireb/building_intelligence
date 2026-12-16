"""Text normalization helpers shared by dataset validation and metrics."""

from __future__ import annotations

import re
import unicodedata

_WHITESPACE = re.compile(r"\s+")
_QUOTE_TRANSLATION = str.maketrans(
    {
        "’": "'",
        "‘": "'",
        "“": '"',
        "”": '"',
        "«": '"',
        "»": '"',
        "–": "-",
        "—": "-",
        "­": "",  # soft hyphen inserted by some PDF producers
    }
)


def normalize_text(text: str, *, fold_accents: bool = False) -> str:
    """Casefold, unify quotes/dashes and collapse whitespace (incl. non-breaking spaces).

    With `fold_accents=True`, diacritics are stripped too ("épaufrure" -> "epaufrure"),
    which makes fact matching robust to LLM answers that drop or change accents.
    """
    value = unicodedata.normalize("NFKC", text).translate(_QUOTE_TRANSLATION).casefold()
    if fold_accents:
        decomposed = unicodedata.normalize("NFKD", value)
        value = "".join(char for char in decomposed if not unicodedata.combining(char))
    return _WHITESPACE.sub(" ", value).strip()
