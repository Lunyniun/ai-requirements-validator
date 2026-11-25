"""Проверка набора требований целиком: ISO/IEC/IEEE 29148:2018 п.5.2.6."""

from __future__ import annotations

from .llm.base import LLMClient
from .models import Requirement, Violation


def check(requirements: list[Requirement], llm: LLMClient) -> list[Violation]:
    """Противоречия, неполнота, пропуски, согласованность набора. requirement_id=None для дефектов набора."""
    # TODO
    raise NotImplementedError("checks_set.check ещё не реализован")
