"""Модели данных пайплайна."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

Severity = Literal["critical", "major", "minor"]
Source = Literal["rule", "llm"]


class Page(BaseModel):
    """Страница исходного документа (для PDF — физическая, для прочих форматов — условная)."""

    number: int = Field(..., ge=1, description="Номер страницы, с 1")
    text: str


class Document(BaseModel):
    """Загруженный документ требований."""

    name: str = Field(..., description="Имя файла документа")
    path: str
    text: str = Field(..., description="Полный текст документа")
    pages: list[Page] = Field(default_factory=list)


class Requirement(BaseModel):
    """Отдельное требование, выделенное из документа."""

    report_id: str = Field(..., description="ID в отчёте, например R-001")
    doc_id: Optional[str] = Field(None, description="ID в документе, если есть (например FR-12)")
    section: Optional[str] = Field(None, description="Раздел документа")
    page: Optional[int] = Field(None, description="Страница документа")
    text: str = Field(..., description="Дословная формулировка/цитата требования")


class Violation(BaseModel):
    """Нарушение критерия качества. Обязано ссылаться на конкретное место документа."""

    requirement_id: Optional[str] = Field(
        None, description="report_id требования; None — нарушение уровня набора"
    )
    criterion: str = Field(..., description="Критерий: неоднозначность, непроверяемость и т.п.")
    standard_ref: str = Field(..., description="Ссылка на стандарт, например 'ISO/IEC/IEEE 29148:2018 п.5.2.5'")
    severity: Severity
    quote: str = Field(..., description="Дословная цитата из документа")
    location: str = Field(..., description="Стр./раздел/ID в документе")
    explanation: str
    fix_suggestion: str
    source: Source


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
