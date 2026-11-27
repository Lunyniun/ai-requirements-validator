"""Клиент для Google Gemini (google-genai)."""

from __future__ import annotations

from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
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


class GeminiClient(LLMClient):
    provider = "gemini"

    def __init__(self, model: str, api_key: str, **kwargs: Any) -> None:
        super().__init__(model, **kwargs)
        self._client = genai.Client(api_key=api_key)

    def _request(self, system: str, messages: list[Message], schema: type[BaseModel]) -> RawResponse:
        contents = [
            types.Content(
                role="model" if m.role == "assistant" else "user",
                parts=[types.Part(text=m.content)],
            )
            for m in messages
        ]
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=TEMPERATURE,
            response_mime_type="application/json",
            response_schema=schema,
        )
        try:
            resp = self._client.models.generate_content(
                model=self.model, contents=contents, config=config
            )
        except genai_errors.APIError as exc:
            raise _map_api_error(exc) from exc
        except (ConnectionError, TimeoutError) as exc:
            raise TransientLLMError(f"сетевая ошибка: {exc}") from exc

        usage = resp.usage_metadata
        return RawResponse(
            text=resp.text or "",
            model=resp.model_version or self.model,
            prompt_tokens=(usage.prompt_token_count or 0) if usage else 0,
            completion_tokens=(usage.candidates_token_count or 0) if usage else 0,
        )


def _map_api_error(exc: genai_errors.APIError) -> Exception:
    code = exc.code or 0
    msg = exc.message or str(exc)
    if code == 402:
        return LLMPaymentError(f"402: {msg}")
    if code in (401, 403):
        return LLMAuthError(f"{code}: {msg}")
    if code == 429 or code >= 500:
        return TransientLLMError(f"{code}: {msg}")
    return LLMError(f"{code}: {msg}")
