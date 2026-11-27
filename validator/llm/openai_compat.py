"""Клиент для OpenAI-совместимых API (DeepSeek и др.)."""

from __future__ import annotations

import json
from typing import Any, Optional

import openai
from pydantic import BaseModel

from .base import (
    TEMPERATURE,
    LLMAuthError,
    LLMClient,
    LLMError,
    LLMPaymentError,
    Message,
    RawResponse,
    TransientLLMError,
)

REQUEST_TIMEOUT_S = 120.0


class OpenAICompatClient(LLMClient):
    provider = "openai_compat"

    def __init__(self, model: str, api_key: str, base_url: str, **kwargs: Any) -> None:
        super().__init__(model, **kwargs)
        # повторы делаем сами (с подсказкой модели), поэтому встроенные выключены
        self._client = openai.OpenAI(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=REQUEST_TIMEOUT_S
        )

    def _request(self, system: str, messages: list[Message], schema: type[BaseModel]) -> RawResponse:
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
        full_system = (
            f"{system}\n\n"
            "Формат ответа: ровно один JSON-объект, строго соответствующий JSON-схеме ниже. "
            "Никакого текста вне JSON.\n"
            f"JSON-схема ответа:\n{schema_json}"
        )
        api_messages: list[dict[str, str]] = [{"role": "system", "content": full_system}]
        api_messages += [{"role": m.role, "content": m.content} for m in messages]

        try:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=api_messages,  # type: ignore[arg-type]
                temperature=TEMPERATURE,
                response_format={"type": "json_object"},
            )
        except openai.APIStatusError as exc:
            raise _map_status_error(exc) from exc
        except (openai.APIConnectionError, openai.APITimeoutError) as exc:
            raise TransientLLMError(f"сетевая ошибка: {exc}") from exc

        choice = resp.choices[0]
        text = choice.message.content or ""
        usage = resp.usage
        return RawResponse(
            text=text,
            model=resp.model or self.model,
            prompt_tokens=usage.prompt_tokens if usage else 0,
            completion_tokens=usage.completion_tokens if usage else 0,
        )


def _map_status_error(exc: openai.APIStatusError) -> Exception:
    code = exc.status_code
    msg = _error_message(exc)
    if code == 402:
        return LLMPaymentError(f"402 Payment Required: {msg}")
    if code in (401, 403):
        return LLMAuthError(f"{code}: {msg}")
    if code == 429 or code >= 500:
        return TransientLLMError(f"{code}: {msg}", retry_after=_retry_after(exc))
    return LLMError(f"{code}: {msg}")


def _retry_after(exc: openai.APIStatusError) -> Optional[float]:
    try:
        value = exc.response.headers.get("retry-after")
        return float(value) if value else None
    except (AttributeError, TypeError, ValueError):
        return None


def _error_message(exc: openai.APIStatusError) -> str:
    body = exc.body
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    return str(exc.message)
