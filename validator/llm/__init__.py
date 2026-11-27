"""LLM-слой: фабрика клиентов и публичные типы."""

from __future__ import annotations

from typing import Any

from ..config import Settings
from .base import (
    LLMAuthError,
    LLMClient,
    LLMError,
    LLMPaymentError,
    LLMReplayMissError,
    LLMStats,
)

__all__ = [
    "get_client",
    "LLMClient",
    "LLMStats",
    "LLMError",
    "LLMAuthError",
    "LLMPaymentError",
    "LLMReplayMissError",
]


def get_client(settings: Settings, **kwargs: Any) -> LLMClient:
    """Создаёт клиента по настройкам. kwargs пробрасываются в LLMClient (use_cache, cache_dir, ...)."""
    if settings.provider == "openai_compat":
        from .openai_compat import OpenAICompatClient

        return OpenAICompatClient(
            model=settings.model,
            api_key=settings.api_key,
            base_url=settings.openai_compat_base_url,
            **kwargs,
        )
    if settings.provider == "gemini":
        from .gemini import GeminiClient

        return GeminiClient(model=settings.model, api_key=settings.api_key, **kwargs)
    raise ValueError(f"Неизвестный провайдер: {settings.provider}")
