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

    print(f"Документ: {doc.name}; требований: {len(seg.requirements)}; режим: {args.mode}\n")
    cols = list(scores)
    print(f"{'Критерий':32} {'эталон':>6} " + " ".join(f"{c:>9}" for c in cols))
    print("-" * (40 + 10 * len(cols)))
    total = Counter(e["criterion"] for e in expected)
    for crit, n in total.most_common():
        row = " ".join(f"{sum(1 for e in scores[c].caught if e['criterion'] == crit):>9}" for c in cols)
        print(f"{crit:32} {n:>6} {row}")
    print("-" * (40 + 10 * len(cols)))
    for label, per_req in (("По требованиям", True), ("Всего (с набором)", False)):
        cells = []
        for c in cols:
            got, tot = scores[c].recall(per_req)
            cells.append(f"{got}/{tot} {got / tot:.0%}".rjust(9))
        print(f"{label:32} {'':>6} " + " ".join(cells))
    print(f"{'Ложные на чистых (' + str(len(CLEAN_IDS)) + ')':32} {'':>6} "
          + " ".join(f"{len(scores[c].clean_fp):>9}" for c in cols))
    print(f"{'Всего находок':32} {'':>6} " + " ".join(f"{len(scores[c].found):>9}" for c in cols))

    st = main_score.single_stats
    if st:
        print(f"\nLLM: пачек {st.batches}, повторов из-за цитат {st.quote_retries}, "
              f"отброшено цитат {st.dropped_quotes}, нераспознанных критериев {st.dropped_criteria}; "
              f"вызовов API {llm.stats.calls}, из кэша {llm.stats.cache_hits}, токенов {llm.stats.total_tokens}")
        for line in st.log:
            print(f"  ! {line}")

    print(f"\nНе пойманы ({args.mode}):")
    for e in main_score.missed:
        print(f"  ✗ {e['req_id'] or 'набор':7} {e['criterion']:30} {e['description']}")

    print(f"\nЛожные срабатывания на чистых требованиях ({', '.join(CLEAN_IDS)}):")
    for v in main_score.clean_fp:
        print(f"  ! {ids.get(v.requirement_id, '?')} [{v.source}] {v.criterion}: «{v.quote}»\n      {v.explanation}")
    if not main_score.clean_fp:
        print("  нет")

    print(f"\nЛишние находки (вне эталона) — для ручного просмотра: {len(main_score.extra)}")
    for v in main_score.extra:
        print(f"  + {ids.get(v.requirement_id, 'набор') if v.requirement_id else 'набор':7} [{v.source}] "
              f"{v.criterion}: «{v.quote}»\n      {v.explanation}")

    if args.verbose:
        print("\nВсе находки:")
        for v in main_score.found:
            print(f"  [{v.severity}/{v.source}] {v.location} | {v.criterion} | «{v.quote}»\n"
                  f"      {v.explanation}\n      → {v.fix_suggestion}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
