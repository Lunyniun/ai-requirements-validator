"""Фабрика LLM-клиентов."""

from __future__ import annotations

from ..config import Settings
from .base import LLMClient


def get_client(settings: Settings) -> LLMClient:
    if settings.provider == "openai_compat":
        from .openai_compat import OpenAICompatClient

        return OpenAICompatClient(
            model=settings.model,
            api_key=settings.api_key,
            base_url=settings.openai_compat_base_url,
        )
    if settings.provider == "gemini":
        from .gemini import GeminiClient

        return GeminiClient(model=settings.model, api_key=settings.api_key)
    raise ValueError(f"Неизвестный провайдер: {settings.provider}")
