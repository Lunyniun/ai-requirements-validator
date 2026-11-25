"""Проверка кодом, что цитаты действительно есть в документе, и поиск их позиции.

Нормализация: регистр, пробелы/переводы строк → один пробел, markdown-** удаляется,
ё→е, типографские кавычки и тире унифицируются. Сначала точный поиск по нормализованному
тексту, затем нечёткий (rapidfuzz) для коротких расхождений.
"""

from __future__ import annotations

from typing import Optional

from rapidfuzz import fuzz

from .models import Document, Violation

DEFAULT_THRESHOLD = 92.0  # rapidfuzz partial_ratio, 0..100
MIN_FUZZY_LEN = 15

_CHAR_MAP = str.maketrans(
    {
        "ё": "е",
        "«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "‘": "'", "’": "'",
        "–": "-", "—": "-", "−": "-", "‑": "-",
        " ": " ", " ": " ",
    }
)


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Нормализованная строка и для каждого её символа — индекс в исходном тексте."""
    out: list[str] = []
    idx: list[int] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("**", i):
            i += 2
            continue
        ch = text[i].translate(_CHAR_MAP)
        if ch.isspace():
            if out and out[-1] != " ":
                out.append(" ")
                idx.append(i)
        else:
            low = ch.lower()
            out.append(low if len(low) == 1 else ch)
            idx.append(i)
        i += 1
    if out and out[-1] == " ":
        out.pop()
        idx.pop()
    return "".join(out), idx


def normalize(text: str) -> str:
    return normalize_with_map(text)[0]


def locate(
    quote: str,
    text: str,
    lo: int = 0,
    hi: Optional[int] = None,
    threshold: float = DEFAULT_THRESHOLD,
) -> Optional[tuple[int, int]]:
    """Позиция [start, end) цитаты в text[lo:hi] (в координатах text) или None."""
    hi = len(text) if hi is None else hi
    q = normalize(quote).strip(" .;")
    if not q:
        return None
    norm, idx = normalize_with_map(text[lo:hi])
    if not norm:
        return None

    pos = norm.find(q)
    if pos >= 0:
        return lo + idx[pos], lo + idx[pos + len(q) - 1] + 1

    if len(q) < MIN_FUZZY_LEN:
        return None
    al = fuzz.partial_ratio_alignment(q, norm, score_cutoff=threshold)
    if al is None or al.dest_end <= al.dest_start:
        return None
    return lo + idx[al.dest_start], lo + idx[al.dest_end - 1] + 1


def verify_quote(quote: str, doc: Document, threshold: float = DEFAULT_THRESHOLD) -> bool:
    """True, если цитата найдена в тексте документа (точно или нечётко)."""
    return locate(quote, doc.text, threshold=threshold) is not None


def filter_verified(violations: list[Violation], doc: Document) -> list[Violation]:
    """Оставляет только нарушения с подтверждённой цитатой."""
    return [v for v in violations if verify_quote(v.quote, doc)]
