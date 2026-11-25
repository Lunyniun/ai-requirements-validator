"""Проверка каждого требования: ISO/IEC/IEEE 29148:2018 п.5.2.5, IEEE 830-1998 п.4.3."""

from __future__ import annotations

from .llm.base import LLMClient
from .models import Requirement, Violation


def check(requirements: list[Requirement], llm: LLMClient) -> list[Violation]:
    """Возвращает нарушения с source='llm' для отдельных требований."""
    # TODO: промпт из prompts/, строгий JSON, temperature 0, валидация через pydantic
    raise NotImplementedError("checks_single.check ещё не реализован")
