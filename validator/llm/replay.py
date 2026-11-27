"""Воспроизведение без ключа: ответы LLM берутся только из папки replay/<документ>/ (формат как у cache/).

Папку создаёт scripts/export_replay.py: в ней ответы ровно одного прогона и replay.json с провайдером и моделью —
ключ кэша зависит от них, поэтому они берутся из replay.json, а не из .env.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from .base import LLMClient, LLMError, Message, RawResponse

META_FILE = "replay.json"


class ReplayClient(LLMClient):
    """LLM-клиент без сети: только сохранённые ответы, промах → LLMReplayMissError."""

    def __init__(self, folder: Path, provider: str, model: str) -> None:
        super().__init__(model, cache_dir=folder, use_cache=True, replay_only=True, max_concurrency=1)
        self.provider = provider  # входит в ключ кэша

    def _request(self, system: str, messages: list[Message], schema: type[BaseModel]) -> RawResponse:
        raise LLMError("режим воспроизведения: обращение к API запрещено")  # недостижимо: промах ловится раньше


def load_replay(folder: Path) -> ReplayClient:
    folder = Path(folder)
    meta_path = folder / META_FILE
    if not meta_path.is_file():
        raise LLMError(f"{folder} — не папка воспроизведения: нет {META_FILE}. "
                       "Создайте её: python scripts/export_replay.py <документ>.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return ReplayClient(folder, meta["provider"], meta["model"])
