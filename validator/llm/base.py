"""Общий интерфейс LLM-клиента."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class LLMClient(ABC):
    """Все вызовы — temperature 0, ответ — строгий JSON."""

    def __init__(self, model: str) -> None:
        self.model = model

    @abstractmethod
    def complete_json(self, system: str, user: str) -> dict[str, Any]:
        """Отправляет промпт и возвращает распарсенный JSON-объект."""
