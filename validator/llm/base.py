"""Общий интерфейс LLM-клиента: строгий JSON, повторы, дисковый кэш, учёт токенов.

Подклассы реализуют только `_request()` — один сырой вызов API — и `_classify_error()`.
Всё остальное (валидация pydantic, повторы с подсказкой модели, кэш, счётчики) — здесь.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, ValidationError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_DIR = PROJECT_ROOT / "cache"

MAX_ATTEMPTS = 3
BASE_DELAY_S = 2.0


# ---------------------------------------------------------------- ошибки


class LLMError(Exception):
    """Нефатальная для программы, но окончательная ошибка LLM (повторы исчерпаны)."""


class LLMPaymentError(LLMError):
    """402: закончился баланс у провайдера."""


class LLMAuthError(LLMError):
    """401/403: неверный ключ или нет доступа к модели."""


class TransientLLMError(Exception):
    """429/5xx/сетевые сбои — имеет смысл повторить."""


# ---------------------------------------------------------------- типы


@dataclass
class Message:
    role: str  # "user" | "assistant"
    content: str


@dataclass
class RawResponse:
    text: str
    model: str  # модель, которую вернул API
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class LLMStats:
    """Счётчики для паспорта отчёта."""

    calls: int = 0  # реальные HTTP-вызовы API (включая повторы)
    cache_hits: int = 0
    retries: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    models_seen: list[str] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "total_tokens": self.total_tokens}


# ---------------------------------------------------------------- клиент


class LLMClient(ABC):
    provider: str = "base"

    def __init__(
        self,
        model: str,
        *,
        cache_dir: Optional[Path] = DEFAULT_CACHE_DIR,
        use_cache: bool = True,
        max_attempts: int = MAX_ATTEMPTS,
        base_delay: float = BASE_DELAY_S,
    ) -> None:
        self.model = model
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.use_cache = use_cache and self.cache_dir is not None
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.stats = LLMStats()
        self._lock = threading.Lock()

    # ---- публичный API

    def generate_json(
        self,
        system: str,
        user: str,
        schema: type[BaseModel],
        validate: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
    ) -> dict[str, Any]:
        """Возвращает ответ модели как dict, гарантированно валидный по `schema`.

        validate(data) -> None | str — дополнительная смысловая проверка; строка с ошибкой
        приводит к повтору с этой подсказкой модели (как при невалидном JSON).
        """
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, sort_keys=True)
        key = self._cache_key(system, user, schema_json)

        cached = self._cache_get(key)
        if cached is not None:
            try:
                data = schema.model_validate(cached).model_dump(mode="json")
                if validate is None or validate(data) is None:
                    with self._lock:
                        self.stats.cache_hits += 1
                    return data
            except ValidationError:
                pass  # схема поменялась — кэш устарел, идём в API

        messages = [Message("user", user)]
        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            if attempt > 1:
                with self._lock:
                    self.stats.retries += 1
                time.sleep(self.base_delay * 2 ** (attempt - 2))

            try:
                raw = self._request_counted(system, messages, schema)
            except TransientLLMError as exc:
                last_error = f"временная ошибка API: {exc}"
                continue

            try:
                data = self._parse(raw.text, schema)
                problem = validate(data) if validate is not None else None
                if problem:
                    raise ValueError(problem)
            except ValueError as exc:
                last_error = str(exc)
                # сообщаем модели, что было не так
                messages = messages + [
                    Message("assistant", raw.text),
                    Message(
                        "user",
                        "Твой предыдущий ответ отклонён: "
                        f"{exc}\nВерни ТОЛЬКО один корректный JSON-объект, строго по схеме, без пояснений.",
                    ),
                ]
                continue

            self._cache_put(key, data, raw)
            return data

        raise LLMError(
            f"{self.provider}/{self.model}: не удалось получить валидный ответ "
            f"за {self.max_attempts} попытки. Последняя ошибка: {last_error}"
        )

    # ---- для подклассов

    @abstractmethod
    def _request(self, system: str, messages: list[Message], schema: type[BaseModel]) -> RawResponse:
        """Один вызов API. Должен бросать TransientLLMError / LLMPaymentError / LLMAuthError / LLMError."""

    # ---- внутреннее

    def _request_counted(
        self, system: str, messages: list[Message], schema: type[BaseModel]
    ) -> RawResponse:
        with self._lock:
            self.stats.calls += 1
        raw = self._request(system, messages, schema)
        with self._lock:
            self.stats.prompt_tokens += raw.prompt_tokens
            self.stats.completion_tokens += raw.completion_tokens
            if raw.model and raw.model not in self.stats.models_seen:
                self.stats.models_seen.append(raw.model)
        return raw

    @staticmethod
    def _parse(text: str, schema: type[BaseModel]) -> dict[str, Any]:
        cleaned = _strip_code_fence(text)
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"невалидный JSON ({exc.msg}, позиция {exc.pos})") from exc
        if not isinstance(obj, dict):
            raise ValueError("ожидался JSON-объект {...}, получено что-то другое")
        try:
            return schema.model_validate(obj).model_dump(mode="json")
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or '<корень>'}: {e['msg']}" for e in exc.errors()
            )
            raise ValueError(f"JSON не соответствует схеме: {problems}") from exc

    def _cache_key(self, system: str, user: str, schema_json: str) -> str:
        h = hashlib.sha256()
        for part in (self.provider, self.model, system, user, schema_json):
            h.update(part.encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()

    def _cache_path(self, key: str) -> Path:
        assert self.cache_dir is not None
        return self.cache_dir / key[:2] / f"{key}.json"

    def _cache_get(self, key: str) -> Optional[dict[str, Any]]:
        if not self.use_cache:
            return None
        path = self._cache_path(key)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))["data"]
        except (OSError, ValueError, KeyError):
            return None

    def _cache_put(self, key: str, data: dict[str, Any], raw: RawResponse) -> None:
        if not self.use_cache:
            return
        path = self._cache_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "provider": self.provider,
            "model": raw.model or self.model,
            "prompt_tokens": raw.prompt_tokens,
            "completion_tokens": raw.completion_tokens,
            "data": data,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def _strip_code_fence(text: str) -> str:
    m = _FENCE_RE.match(text)
    return m.group(1) if m else text.strip()
