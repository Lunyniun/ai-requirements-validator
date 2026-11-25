"""Загрузка документа требований: PDF (основной), DOCX, MD, TXT."""

from __future__ import annotations

from pathlib import Path

from .models import Document

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".md", ".txt")


def load_document(path: Path) -> Document:
    """Возвращает Document с полным текстом и разбиением по страницам."""
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"Неподдерживаемый формат '{ext}'. Поддерживаются: {', '.join(SUPPORTED_EXTENSIONS)}"
        )
    # TODO: pdf -> pdfplumber (постранично), docx -> python-docx, md/txt -> read_text(utf-8)
    raise NotImplementedError("loader.load_document ещё не реализован")
