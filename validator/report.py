"""Сборка отчёта кодом (jinja2), а не LLM."""

from __future__ import annotations

from pathlib import Path

from .models import Report

TEMPLATES_DIR = Path(__file__).parent / "templates"


def write(report: Report, output: Path) -> None:
    """Рендерит отчёт (паспорт, разбиение, проверки, сводка, заключение) в файл."""
    # TODO: jinja2.Environment(loader=FileSystemLoader(TEMPLATES_DIR)), шаблон report.md.j2
    raise NotImplementedError("report.write ещё не реализован")
