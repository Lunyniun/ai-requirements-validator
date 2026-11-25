"""Оценка качества проверок на фикстуре с эталоном.

    python scripts/eval.py [путь] [--mode rules|llm|combined] [--no-cache] [-v]

combined (по умолчанию) считает также rules и llm, чтобы показать вклад каждого.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from validator.config import ConfigError, load_settings  # noqa: E402
from validator.evaluation import CLEAN_IDS, FIXTURES, by_report_doc_id, load_expected, run  # noqa: E402
from validator.llm import get_client  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("path", nargs="?", type=Path, default=FIXTURES / "sample_requirements.pdf")
    p.add_argument("--mode", choices=["rules", "llm", "combined"], default="combined")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true", help="все находки выбранного режима")
    args = p.parse_args()
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(errors="replace")  # type: ignore[attr-defined]

    modes = {"rules": ["rules"], "llm": ["llm"], "combined": ["rules", "llm", "combined"]}[args.mode]
    llm = None
    if args.mode != "rules":
        try:
            llm = get_client(load_settings(), use_cache=not args.no_cache)
        except ConfigError as exc:
            print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
            return 2

    doc, seg, scores = run(args.path, modes, llm)
    ids = by_report_doc_id(seg)
    main_score = scores[args.mode]
    expected = load_expected()

    def label(v) -> str:
        return ids.get(v.requirement_id, "?") if v.requirement_id else (v.id or "набор")

    print(f"Документ: {doc.name}; требований: {len(seg.requirements)}; режим: {args.mode}\n")
    cols = list(scores)
    width = 40 + 11 * len(cols)
    print(f"{'Критерий':32} {'эталон':>6} " + " ".join(f"{c:>10}" for c in cols))
    print("-" * width)
    total = Counter(e["criterion"] for e in expected)
    for crit, n in total.most_common():
        row = " ".join(f"{sum(1 for e in scores[c].caught if e['criterion'] == crit):>10}" for c in cols)
        print(f"{crit:32} {n:>6} {row}")
    print("-" * width)
    for title, scope in (("По требованиям", "req"), ("Набор", "set"), ("ВСЕГО", "all")):
        cells = []
        for c in cols:
            got, tot = scores[c].recall(scope)
            cells.append(f"{got}/{tot} {got / tot:.0%}".rjust(10))
        print(f"{title:32} {'':>6} " + " ".join(cells))
    print(f"{'Ложные на чистых (' + str(len(CLEAN_IDS)) + ')':32} {'':>6} "
          + " ".join(f"{len(scores[c].clean_fp):>10}" for c in cols))
    print(f"{'Находок (без ссылок see_also)':32} {'':>6} " + " ".join(f"{len(scores[c].counted):>10}" for c in cols))
    print(f"{'  из них уровня набора':32} {'':>6} "
          + " ".join(f"{sum(1 for v in scores[c].counted if not v.requirement_id):>10}" for c in cols))

    if main_score.single_stats or main_score.set_stats:
        s1, s2 = main_score.single_stats, main_score.set_stats
        print(f"\nLLM по требованиям: пачек {s1.batches}, повторов из-за цитат {s1.quote_retries}, "
              f"отброшено цитат {s1.dropped_quotes}")
        print(f"LLM набор: вызовов {s2.llm_calls}, повторов из-за цитат {s2.quote_retries}, "
              f"отброшено цитат {s2.dropped_quotes}")
        print(f"API всего: вызовов {llm.stats.calls}, из кэша {llm.stats.cache_hits}, токенов {llm.stats.total_tokens}")
        for line in (s1.log + s2.log):
            print(f"  ! {line}")
        if main_score.aspects:
            print("Полнота по чек-листу: " + ", ".join(f"{k}={v}" for k, v in main_score.aspects.items()))

    print(f"\nНе пойманы ({args.mode}):")
    for e in main_score.missed:
        print(f"  ✗ {e['req_id'] or 'набор':7} {e['criterion']:30} {e['description']}")
    if not main_score.missed:
        print("  нет")

    print(f"\nЛожные срабатывания на чистых требованиях ({', '.join(CLEAN_IDS)}):")
    for v in main_score.clean_fp:
        print(f"  ! {label(v)} [{v.source}] {v.criterion}: «{v.quote}»\n      {v.explanation}")
    if not main_score.clean_fp:
        print("  нет")

    print(f"\nЛишние находки уровня НАБОРА (вне эталона) — для ручного просмотра: {len(main_score.extra_set)}")
    for v in main_score.extra_set:
        print(f"  + {label(v):5} [{v.source}/{v.severity}] {v.criterion}: {v.location}\n"
              f"      «{v.quote}»\n      {v.explanation}")

    print(f"\nЛишние находки по требованиям (вне эталона): {len(main_score.extra_req)}")
    for v in main_score.extra_req:
        print(f"  + {label(v):7} [{v.source}] {v.criterion}: «{v.quote}»\n      {v.explanation}")

    if args.verbose:
        print("\nВсе находки:")
        for v in main_score.found:
            ref = f" → см. {v.see_also}" if v.see_also else ""
            print(f"  {v.id or ''} [{v.severity}/{v.source}] {v.location} | {v.criterion}{ref} | «{v.quote}»\n"
                  f"      {v.explanation}\n      → {v.fix_suggestion}")
            for o in v.occurrences:
                print(f"        • {o.location}: «{o.quote}»")
    return 0


if __name__ == "__main__":
    sys.exit(main())
