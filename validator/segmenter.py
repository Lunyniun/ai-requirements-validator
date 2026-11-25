"""Разбиение документа на отдельные требования."""

from __future__ import annotations

from .models import Document, Requirement


def segment(doc: Document) -> list[Requirement]:
    """Выделяет требования: сохраняет ID из документа, если есть; иначе назначает свои (R-001…)."""
    # TODO: эвристики по ID/нумерации/модальным глаголам ("должен", "shall") + при необходимости LLM
    raise NotImplementedError("segmenter.segment ещё не реализован")
