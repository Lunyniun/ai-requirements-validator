"""Проверка кодом, что цитаты из нарушений действительно есть в документе."""

from __future__ import annotations

from .models import Document, Violation

DEFAULT_THRESHOLD = 90  # rapidfuzz partial_ratio, 0..100


def verify_quote(quote: str, doc: Document, threshold: int = DEFAULT_THRESHOLD) -> bool:
    """True, если цитата найдена в тексте документа (точно или нечётко с учётом нормализации)."""
    # TODO: нормализация пробелов/кавычек/переносов + rapidfuzz.fuzz.partial_ratio
    raise NotImplementedError("quote_verify.verify_quote ещё не реализован")


def filter_verified(violations: list[Violation], doc: Document) -> list[Violation]:
    """Оставляет только нарушения с подтверждённой цитатой."""
    return [v for v in violations if verify_quote(v.quote, doc)]
