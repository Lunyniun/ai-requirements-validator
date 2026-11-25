"""Точка входа: python -m validator <путь_к_ТЗ> <путь_к_отчёту>."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .config import ConfigError, load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m validator",
        description="Статическая проверка качества документа требований "
        "(ISO/IEC/IEEE 29148:2018 п.5.2.5–5.2.6, IEEE 830-1998 п.4.3).",
    )
    parser.add_argument("input", type=Path, help="Путь к ТЗ (PDF, DOCX, MD, TXT)")
    parser.add_argument("output", type=Path, help="Путь к файлу отчёта")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if not args.input.is_file():
        print(f"Ошибка: файл не найден: {args.input}", file=sys.stderr)
        return 1

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    # TODO: пайплайн
    #   doc = loader.load_document(args.input)
    #   reqs = segmenter.segment(doc)
    #   violations = rules.check(reqs) + checks_single.check(reqs, llm) + checks_set.check(reqs, llm)
    #   violations = quote_verify.filter_verified(violations, doc)
    #   report.write(...)
    print(
        f"Каркас: провайдер={settings.provider}, модель={settings.model}. "
        "Пайплайн ещё не реализован.",
        file=sys.stderr,
    )
    return 3
