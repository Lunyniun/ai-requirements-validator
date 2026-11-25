"""Клиент для OpenAI-совместимых API (DeepSeek и др.)."""

from __future__ import annotations

from typing import Any

from .base import LLMClient


class OpenAICompatClient(LLMClient):
    def __init__(self, model: str, api_key: str, base_url: str) -> None:
        super().__init__(model)
        self._api_key = api_key
        self._base_url = base_url

    def complete_json(self, system: str, user: str) -> dict[str, Any]:
        # TODO: openai.OpenAI(api_key, base_url).chat.completions.create(
        #   model, messages, temperature=0, response_format={"type": "json_object"}) -> json.loads
        raise NotImplementedError("OpenAICompatClient.complete_json ещё не реализован")
