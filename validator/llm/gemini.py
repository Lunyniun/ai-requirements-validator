"""Клиент для Google Gemini (google-genai)."""

from __future__ import annotations

from typing import Any

from .base import LLMClient


class GeminiClient(LLMClient):
    def __init__(self, model: str, api_key: str) -> None:
        super().__init__(model)
        self._api_key = api_key

    def complete_json(self, system: str, user: str) -> dict[str, Any]:
        # TODO: google.genai.Client(api_key).models.generate_content(
        #   model, contents, config={temperature: 0, response_mime_type: "application/json",
        #   system_instruction: system}) -> json.loads
        raise NotImplementedError("GeminiClient.complete_json ещё не реализован")
