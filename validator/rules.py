"""Детерминированные проверки без LLM (размытые слова, отсутствие метрик и т.п.)."""

from __future__ import annotations

from .models import Requirement, Violation


def check(requirements: list[Requirement]) -> list[Violation]:
    """Возвращает нарушения с source='rule'."""
    # TODO: словари неоднозначных слов ("быстро", "удобно", "и т.д.", "по возможности"...)
    raise NotImplementedError("rules.check ещё не реализован")
