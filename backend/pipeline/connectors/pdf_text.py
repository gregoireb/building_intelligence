"""Page text from PDFium (pypdfium2), character by character.

PDFium's text API returns codes that need care before the text is chunked:

- code 2 (or U+FFFE) stands for a hyphen at the end of a line, the line break included: it is
  written back as "-" followed by a newline, as printed on the page;
- generated line breaks are "\\r\\n": they become "\\n";
- symbol fonts (Symbol, Wingdings, ZapfDingbats) without a Unicode map give private-use codes
  (or plain letters, for ZapfDingbats): known bullets and signs are mapped to their characters;
- a NUL code or a lone surrogate becomes U+FFFD, so it shows up instead of vanishing.

Not thread-safe (PDFium is not): callers serialize the calls (see `pdf_connector`).
"""

from __future__ import annotations

import ctypes
import unicodedata
from collections.abc import Iterator

import pypdfium2 as pdfium
from pypdfium2 import raw

_LINE_END_HYPHENS = {0x02, 0xFFFE}
_REPLACEMENT = "\ufffd"

# Symbol font codes worth keeping in inspection reports: Greek letters, maths signs, bullets.
_SYMBOL = dict(zip(range(0x41, 0x5B), "ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ", strict=True))
_SYMBOL |= dict(zip(range(0x61, 0x7B), "αβχδεφγηιϕκλμνοπθρστυϖωξψζ", strict=True))
_SYMBOL |= {
    0x2D: "−", 0xA3: "≤", 0xA5: "∞", 0xAE: "→", 0xB0: "°", 0xB1: "±", 0xB3: "≥", 0xB4: "×",
    0xB7: "•", 0xB8: "÷", 0xB9: "≠", 0xBB: "≈", 0xBC: "…", 0xD6: "√", 0xD7: "⋅", 0xE5: "∑",
}  # fmt: skip
_WINGDINGS = {
    0x6C: "●", 0x6E: "■", 0x6F: "☐", 0x71: "❑", 0x75: "◆", 0x76: "❖", 0x77: "◆", 0x9E: "·",
    0x9F: "•", 0xA1: "○", 0xA7: "▪", 0xA8: "☐", 0xD8: "➢", 0xE0: "→", 0xE8: "➔", 0xF0: "⇨",
    0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑",
}  # fmt: skip
_DINGBATS = {
    0x33: "✓", 0x34: "✔", 0x35: "✕", 0x36: "✖", 0x37: "✗", 0x38: "✘", 0x6C: "●", 0x6D: "❍",
    0x6E: "■", 0x6F: "❏", 0x70: "❐", 0x71: "❑", 0x72: "❒", 0x73: "▲", 0x74: "▼", 0x75: "◆",
    0x76: "❖",
}  # fmt: skip


def page_text(text_page: pdfium.PdfTextPage) -> str:
    """All the text of a page, in PDFium's reading order, with `\\n` line breaks."""
    codes = [raw.FPDFText_GetUnicode(text_page, i) for i in range(text_page.count_chars())]
    parts: list[str] = []
    for index, char in _characters(codes):
        if ord(char) in _LINE_END_HYPHENS:
            parts.append("-\n")
        elif char == "\r":
            continue  # PDFium ends lines with "\r\n"
        elif unicodedata.category(char) == "Co" or (char.isascii() and char.isalpha()):
            parts.append(_from_symbol_font(text_page, index, char))
        else:
            parts.append(char)
    return "".join(parts)


def _characters(codes: list[int]) -> Iterator[tuple[int, str]]:
    """Decode UTF-16 codes; surrogate pairs are joined, broken codes become U+FFFD."""
    skip = False
    for index, code in enumerate(codes):
        if skip:
            skip = False
            continue
        following = codes[index + 1] if index + 1 < len(codes) else 0
        if 0xD800 <= code < 0xDC00 and 0xDC00 <= following < 0xE000:
            skip = True
            yield index, chr(0x10000 + ((code - 0xD800) << 10) + (following - 0xDC00))
        elif code == 0 or 0xD800 <= code < 0xE000:
            yield index, _REPLACEMENT
        else:
            yield index, chr(code)


def _from_symbol_font(text_page: pdfium.PdfTextPage, index: int, char: str) -> str:
    """The character a symbol font draws for `char`, or `char` itself when not a known case."""
    private = unicodedata.category(char) == "Co"
    font = _font_name(text_page, index).lower()
    code = ord(char) & 0xFF
    if "dingbats" in font:  # ZapfDingbats: "l" is the round bullet, "n" the square one
        return _DINGBATS.get(code, char)
    if not private:
        return char
    if "wingdings" in font:
        return _WINGDINGS.get(code, char)
    if "symbol" in font:
        return _SYMBOL.get(code, char)
    return char


def _font_name(text_page: pdfium.PdfTextPage, index: int) -> str:
    buffer, flags = ctypes.create_string_buffer(128), ctypes.c_int()
    raw.FPDFText_GetFontInfo(text_page, index, buffer, len(buffer), flags)
    return buffer.value.decode("utf-8", "replace")
