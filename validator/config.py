"""Конфигурация из .env / переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

PROVIDERS = ("openai_compat", "gemini")

DEFAULT_PROVIDER = "openai_compat"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODELS = {"openai_compat": DEFAULT_MODEL, "gemini": "gemini-2.5-flash"}


class ConfigError(Exception):
    """Ошибка конфигурации с понятным пользователю сообщением."""


@dataclass(frozen=True)
class Settings:
    provider: str
    model: str
    openai_compat_base_url: str
    openai_compat_api_key: Optional[str]
    gemini_api_key: Optional[str]

    @property
    def api_key(self) -> str:
        key = self.openai_compat_api_key if self.provider == "openai_compat" else self.gemini_api_key
        assert key  # гарантируется load_settings()
        return key


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def load_settings(provider: Optional[str] = None, model: Optional[str] = None) -> Settings:
    """Читает .env (не перезаписывая уже заданные переменные окружения) и валидирует настройки.
    provider/model — переопределение из командной строки; если провайдер сменён, а модель не указана,
    берётся модель по умолчанию этого провайдера."""
    load_dotenv(override=False)

    env_provider = _env("LLM_PROVIDER", DEFAULT_PROVIDER)
    provider = provider or env_provider
    if provider not in PROVIDERS:
        raise ConfigError(
            f"Неизвестный LLM_PROVIDER='{provider}'. Допустимые значения: {', '.join(PROVIDERS)}."
        )

    settings = Settings(
        provider=provider,
        model=model or (_env("LLM_MODEL", DEFAULT_MODEL) if provider == env_provider
                        else DEFAULT_MODELS[provider]),
        openai_compat_base_url=_env("OPENAI_COMPAT_BASE_URL", DEFAULT_BASE_URL),
        openai_compat_api_key=_env("OPENAI_COMPAT_API_KEY"),
        gemini_api_key=_env("GEMINI_API_KEY"),
    )

    key_name = "OPENAI_COMPAT_API_KEY" if provider == "openai_compat" else "GEMINI_API_KEY"
    key_value = settings.openai_compat_api_key if provider == "openai_compat" else settings.gemini_api_key
    if not key_value:
        raise ConfigError(
            f"Не задан ключ {key_name} для провайдера '{provider}'.\n"
            "Скопируйте .env.example в .env и впишите ключ "
            "(как получить ключ — см. README.md, раздел «Ключ LLM»)."
        )
    return settings
