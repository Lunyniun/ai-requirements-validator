"""Модели данных пайплайна."""

from __future__ import annotations

import bisect
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

from .criteria import Criterion

Severity = Literal["critical", "major", "minor"]
Source = Literal["rule", "llm", "rule+llm"]
SegmentMethod = Literal["regex", "llm", "modal"]

NO_DOC_ID = "—"


class Page(BaseModel):
    """Страница документа: диапазон символов [start, end) в Document.text."""

    number: int = Field(..., ge=1, description="Номер страницы, с 1")
    start: int
    end: int


class HeadingHint(BaseModel):
    """Строка, распознанная как заголовок по оформлению (крупный/жирный шрифт в PDF)."""

    start: int = Field(..., description="Начало строки в Document.text")
    level: int = Field(..., ge=1, description="Уровень по размеру шрифта: 1 — самый крупный")


class Document(BaseModel):
    """Загруженный документ требований (колонтитулы и номера страниц уже удалены)."""

    name: str = Field(..., description="Имя файла документа")
    path: str
    format: str = Field(..., description="pdf | docx | md | txt")
    text: str = Field(..., description="Полный очищенный текст документа")
    pages: list[Page] = Field(default_factory=list)
    has_pages: bool = Field(False, description="True только для форматов с реальными страницами (PDF)")
    heading_hints: list[HeadingHint] = Field(default_factory=list)

    def page_at(self, offset: int) -> Optional[int]:
        """Номер страницы для позиции в тексте; None, если у формата нет страниц."""
        if not self.has_pages or not self.pages:
            return None
        starts = [p.start for p in self.pages]
        i = bisect.bisect_right(starts, offset) - 1
        return self.pages[max(i, 0)].number

    def page_text(self, number: int) -> str:
        for p in self.pages:
            if p.number == number:
                return self.text[p.start : p.end]
        raise KeyError(number)


class Section(BaseModel):
    """Раздел документа (по заголовку)."""

    number: str = Field("", description="Номер раздела, например '3.2'; пусто, если не нумерован")
    title: str
    heading: str = Field("", description="Заголовок дословно, как в документе (для цитирования)")
    level: int = 1
    page: Optional[int] = None
    start: int = Field(..., description="Позиция заголовка в Document.text")

    @property
    def label(self) -> str:
        return f"{self.number} {self.title}".strip()


class Requirement(BaseModel):
    """Отдельное требование, выделенное из документа."""

    report_id: str = Field(..., description="ID в отчёте: ID документа или R-001…")
    doc_id: str = Field(NO_DOC_ID, description="ID в документе (FR-12, 3.2.1); '—', если нет")
    section: Optional[str] = Field(None, description="Раздел: номер + заголовок")
    page: Optional[int] = Field(None, description="Страница начала требования (только PDF)")
    text: str = Field(..., description="Дословная формулировка требования (без ID)")
    start: Optional[int] = Field(None, description="Начало требования в Document.text")
    end: Optional[int] = Field(None, description="Конец требования в Document.text")


class SegmentationResult(BaseModel):
    requirements: list[Requirement] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)
    method: SegmentMethod = "regex"
    warnings: list[str] = Field(default_factory=list)


class Occurrence(BaseModel):
    """Одно место в документе, относящееся к нарушению (для противоречий, терминологии, полноты)."""

    requirement_id: Optional[str] = None
    quote: str
    location: str


class Violation(BaseModel):
    """Нарушение критерия качества. Обязано ссылаться на конкретное место документа."""

    id: Optional[str] = Field(None, description="Номер нарушения набора: S-01, S-02…")
    requirement_id: Optional[str] = Field(
        None, description="report_id требования; None — нарушение уровня набора"
    )
    criterion: Criterion = Field(..., description="Критерий из фиксированного списка criteria.CRITERIA")
    standard_ref: str = Field(..., description="Ссылка на стандарт, например 'ISO/IEC/IEEE 29148:2018 п.5.2.5'")
    severity: Severity
    quote: str = Field(..., description="Дословная цитата из документа")
    location: str = Field(..., description="Стр./раздел/ID в документе")
    explanation: str
    fix_suggestion: str
    source: Source
    see_also: Optional[str] = Field(
        None, description="Ссылка на нарушение набора (S-xx), которое уже учитывает этот дефект — не считать дважды"
    )
    related_requirement_ids: list[str] = Field(default_factory=list, description="Все требования, затронутые нарушением")
    occurrences: list[Occurrence] = Field(default_factory=list, description="Все цитаты-вхождения (для набора)")
    aspect: Optional[str] = Field(None, description="Аспект чек-листа полноты")


class RunInfo(BaseModel):
    """Паспорт запуска."""

    document_name: str
    run_at: datetime
    model: str
    provider: str
    agent_version: str = Field(..., description="git commit/tag агента")


class Report(BaseModel):
    """Всё, что нужно шаблону отчёта."""

    run: RunInfo
    requirements: list[Requirement] = Field(default_factory=list)
    violations: list[Violation] = Field(default_factory=list)
    conclusion: str = ""
