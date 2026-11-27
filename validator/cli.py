"""Точки входа:
    python -m validator <путь_к_ТЗ> <путь_к_отчёту> [--provider] [--model] [--no-cache] [--html]
    python -m validator segment <файл> [--no-llm]        — отладка: таблица разбиения
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .config import PROVIDERS, ConfigError, load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m validator",
        description="Статическая проверка качества документа требований "
        "(ISO/IEC/IEEE 29148:2018 п.5.2.5–5.2.6, IEEE 830-1998 п.4.3).",
        epilog="Рядом с отчётом всегда сохраняется <отчёт>.json с сырыми данными. "
        "Отладка разбиения: python -m validator segment <файл> [--no-llm]",
    )
    parser.add_argument("input", type=Path, help="Путь к ТЗ (PDF, DOCX, MD, TXT)")
    parser.add_argument("output", type=Path, help="Путь к файлу отчёта (Markdown), например output/report.md")
    parser.add_argument("--provider", choices=PROVIDERS, help="LLM-провайдер (по умолчанию — из .env)")
    parser.add_argument("--model", help="Модель LLM (по умолчанию — из .env)")
    parser.add_argument("--no-cache", action="store_true", help="не брать ответы LLM из кэша")
    parser.add_argument("--html", action="store_true", help="дополнительно сохранить HTML-версию отчёта рядом")
    parser.add_argument("--replay", type=Path, metavar="ПАПКА",
                        help="воспроизведение без ключа и без API: ответы LLM только из папки "
                             "(создаётся scripts/export_replay.py), например replay/sample_requirements")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _utf8_stdout()
    if argv and argv[0] == "segment":
        return segment_command(argv[1:])

    args = build_parser().parse_args(argv)

    if not args.input.is_file():
        print(f"Ошибка: файл не найден: {args.input}", file=sys.stderr)
        return 1
    if args.input.suffix.lower() not in {".pdf", ".docx", ".md", ".markdown", ".txt"}:
        print(f"Ошибка: неподдерживаемый формат «{args.input.suffix}». Поддерживаются PDF, DOCX, MD, TXT.",
              file=sys.stderr)
        return 1

    from . import report
    from .llm import LLMAuthError, LLMError, LLMPaymentError, LLMReplayMissError, get_client
    from .pipeline import run

    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    base_url = ""
    if args.replay is not None:
        from .llm.replay import load_replay

        try:
            llm = load_replay(args.replay)
        except LLMError as exc:
            print(f"Ошибка: {exc}", file=sys.stderr)
            return 7
        provider, model = llm.provider, llm.model
        mode = f", воспроизведение из {args.replay} без обращения к API"
    else:
        try:
            settings = load_settings(provider=args.provider, model=args.model)
        except ConfigError as exc:
            print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
            return 2
        provider, model, base_url = settings.provider, settings.model, settings.openai_compat_base_url
        llm = get_client(settings, use_cache=not args.no_cache)
        mode = ", без кэша" if args.no_cache else ""

    progress(f"Валидатор ТЗ {__version__}: {args.input.name} → {args.output} "
             f"(провайдер {provider}, модель {model}{mode})")
    try:
        result = run(args.input, llm, provider=provider, model=model, progress=progress)
    except LLMReplayMissError as exc:
        print(f"Ошибка воспроизведения: {exc}", file=sys.stderr)
        return 7
    except LLMPaymentError as exc:
        print(f"Ошибка: у провайдера LLM закончился баланс (402). Пополните баланс "
              f"{'DeepSeek' if 'deepseek' in base_url else 'провайдера'} и повторите. "
              f"Подробности: {exc}", file=sys.stderr)
        return 4
    except LLMAuthError as exc:
        print(f"Ошибка: ключ LLM отклонён (401/403) — проверьте ключ в .env. Подробности: {exc}", file=sys.stderr)
        return 5
    except LLMError as exc:
        print(f"Ошибка LLM: {exc}", file=sys.stderr)
        return 6
    except ValueError as exc:  # не удалось прочитать документ
        print(f"Ошибка чтения документа: {exc}", file=sys.stderr)
        return 1

    progress("Сборка отчёта…")
    written = report.write(result, args.output, html=args.html)
    ctx = report.build_context(result)
    s, v = ctx["summary"], ctx["verdict"]
    progress(f"Готово за {result.duration_s:.1f} с. Требований: {s.total}; уникальных нарушений: {len(s.unique)} "
             f"(критичных {s.by_severity['critical']}). Вердикт: {v.title}.")
    for path in (written.markdown, written.html, written.json):
        if path:
            progress(f"  {path}")
    return 0


def segment_command(argv: Sequence[str]) -> int:
    from .llm import LLMError, get_client
    from .loader import load_document
    from .segmenter import segment

    p = argparse.ArgumentParser(prog="python -m validator segment", description="Показать разбиение ТЗ на требования")
    p.add_argument("input", type=Path)
    p.add_argument("--no-llm", action="store_true", help="не использовать LLM-сегментацию")
    p.add_argument("--no-cache", action="store_true", help="не брать ответы LLM из кэша")
    args = p.parse_args(argv)

    try:
        doc = load_document(args.input)
    except (ValueError, FileNotFoundError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    llm = None
    if not args.no_llm:
        try:
            llm = get_client(load_settings(), use_cache=not args.no_cache)
        except ConfigError as exc:
            print(f"(LLM недоступна: {exc.args[0].splitlines()[0]})", file=sys.stderr)

    try:
        seg = segment(doc, llm)
    except LLMError as exc:
        print(f"Ошибка LLM: {exc}", file=sys.stderr)
        return 6

    print(f"Документ: {doc.name} ({doc.format}, страниц: {len(doc.pages) if doc.has_pages else '—'})")
    print(f"Метод: {seg.method}; требований: {len(seg.requirements)}; разделов: {len(seg.sections)}\n")
    rows = [(r.report_id, r.doc_id, r.section or "—", str(r.page or "—"), r.text) for r in seg.requirements]
    _print_table(("ID отчёта", "ID док.", "Раздел", "Стр.", "Формулировка"), rows, widths=(10, 8, 34, 4, 70))

    print("\nРазделы:")
    for s in seg.sections:
        print(f"  {'  ' * (s.level - 1)}{s.label}" + (f"  (стр. {s.page})" if s.page else ""))
    for w in seg.warnings:
        print(f"! {w}")
    if llm is not None and (llm.stats.calls or llm.stats.cache_hits):
        st = llm.stats
        print(f"\nLLM: вызовов {st.calls}, из кэша {st.cache_hits}, токенов {st.total_tokens}")
    return 0


def _print_table(header: Sequence[str], rows: list[Sequence[str]], widths: Sequence[int]) -> None:
    def cut(s: str, w: int) -> str:
        return s if len(s) <= w else s[: w - 1] + "…"

    line = " | ".join(cut(h, w).ljust(w) for h, w in zip(header, widths))
    print(line)
    print("-+-".join("-" * w for w in widths))
    for row in rows:
        print(" | ".join(cut(c, w).ljust(w) for c, w in zip(row, widths)))


def _utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
