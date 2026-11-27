"""Оценка качества проверок на фикстурах с эталоном.

    python scripts/eval.py [путь] [--mode rules|llm|combined] [--no-cache] [-v]
    python scripts/eval.py --all [--mode ...] [-q]     — основная фикстура + holdout, итоговая таблица

combined (по умолчанию) считает также rules и llm, чтобы показать вклад каждого.
Эталоны: tests/fixtures/expected_defects.json (основная), tests/fixtures/holdout/expected_defects.json.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from validator.config import ConfigError, load_settings  # noqa: E402
from validator.evaluation import FIXTURES, HOLDOUT, by_report_doc_id, load_gold, run  # noqa: E402
from validator.llm import get_client  # noqa: E402

ALL_FILES = [FIXTURES / "sample_requirements.pdf", HOLDOUT / "holdout_table.docx", HOLDOUT / "holdout_noid.pdf",
             HOLDOUT / "holdout_en.md"]


def pct(got: int, tot: int) -> str:
    return f"{got}/{tot} {got / tot:.0%}" if tot else "—"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("path", nargs="?", type=Path, default=FIXTURES / "sample_requirements.pdf")
    p.add_argument("--mode", choices=["rules", "llm", "combined"], default="combined")
    p.add_argument("--all", action="store_true", help="все фикстуры (основная + holdout) и итоговая таблица")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true", help="все находки выбранного режима")
    p.add_argument("-q", "--quiet", action="store_true", help="без списков лишних находок")
    args = p.parse_args()
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(errors="replace")  # type: ignore[attr-defined]

    llm = None
    if args.mode != "rules":
        try:
            llm = get_client(load_settings(), use_cache=not args.no_cache)
        except ConfigError as exc:
            print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
            return 2

    if not args.all:
        evaluate(args.path, args.mode, llm, args.verbose, brief=args.quiet)
        return 0

    rows = []
    for path in ALL_FILES:
        t0 = time.perf_counter()
        _, _, _, sc = evaluate(path, args.mode, llm, args.verbose, brief=args.quiet)
        rows.append((path.name, sc, time.perf_counter() - t0))
        print("=" * 100)
    print(f"\nИТОГО (режим {args.mode}):")
    hdr = (f"{'Файл':26} {'разбиение':>10} {'по треб.':>12} {'набор':>8} {'всего':>12} "
           f"{'ложные':>7} {'лишние':>7} {'время':>7}")
    print(hdr)
    print("-" * len(hdr))
    tot = [0] * 7
    for name, sc, dt in rows:
        rg, rt = sc.recall("req")
        sg, st = sc.recall("set")
        ag, at = sc.recall("all")
        seg_cell = f"{sc.n_found}/{sc.n_expected}" + ("*" if sc.unresolved else "")
        print(f"{name:26} {seg_cell:>10} {pct(rg, rt):>12} {f'{sg}/{st}':>8} {pct(ag, at):>12} "
              f"{len(sc.false_positives):>7} {len(sc.extra):>7} {dt:>6.1f}с")
        for i, x in enumerate((rg, rt, sg, st, ag, at, len(sc.false_positives))):
            tot[i] += x
    print("-" * len(hdr))
    print(f"{'ВСЕГО':26} {'':>10} {pct(tot[0], tot[1]):>12} {f'{tot[2]}/{tot[3]}':>8} {pct(tot[4], tot[5]):>12} "
          f"{tot[6]:>7}")
    if any(sc.unresolved for _, sc, _ in rows):
        print("* — часть требований эталона не найдена при разбиении")
    if llm is not None:
        print(f"API: вызовов {llm.stats.calls}, из кэша {llm.stats.cache_hits}, токенов {llm.stats.total_tokens}")
    return 0


def evaluate(path: Path, mode: str, llm, verbose: bool, brief: bool = False):
    modes = {"rules": ["rules"], "llm": ["llm"], "combined": ["rules", "llm", "combined"]}[mode]
    doc, seg, scores = run(path, modes, llm)
    ids = by_report_doc_id(seg)
    main_score = scores[mode]
    gold = load_gold(path)

    def label(v) -> str:
        if not v.requirement_id:
            return v.id or "набор"
        d = ids.get(v.requirement_id, "?")
        return v.requirement_id if d in ("—", v.requirement_id) else f"{v.requirement_id}({d})"

    print(f"Документ: {doc.name}; требований: {len(seg.requirements)} (эталон {gold.n_requirements}); "
          f"разбиение: {seg.method}; режим: {mode}\n")
    if main_score.unresolved:
        print(f"! Не найдены при разбиении требования эталона: {main_score.unresolved}\n")
    cols = list(scores)
    width = 40 + 11 * len(cols)
    print(f"{'Критерий':32} {'эталон':>6} " + " ".join(f"{c:>10}" for c in cols))
    print("-" * width)
    total = Counter(e["criterion"] for e in gold.defects)
    for crit, n in total.most_common():
        row = " ".join(f"{sum(1 for e in scores[c].caught if e['criterion'] == crit):>10}" for c in cols)
        print(f"{crit:32} {n:>6} {row}")
    print("-" * width)
    for title, scope in (("По требованиям", "req"), ("Набор", "set"), ("ВСЕГО", "all")):
        print(f"{title:32} {'':>6} " + " ".join(pct(*scores[c].recall(scope)).rjust(10) for c in cols))
    print(f"{'Ложные (чистые+запрещённые)':32} {'':>6} "
          + " ".join(f"{len(scores[c].false_positives):>10}" for c in cols))
    print(f"{'Находок (без ссылок see_also)':32} {'':>6} " + " ".join(f"{len(scores[c].counted):>10}" for c in cols))
    print(f"{'  из них уровня набора':32} {'':>6} "
          + " ".join(f"{sum(1 for v in scores[c].counted if not v.requirement_id):>10}" for c in cols))

    if main_score.single_stats or main_score.set_stats:
        s1, s2 = main_score.single_stats, main_score.set_stats
        print(f"\nLLM по требованиям: пачек {s1.batches}, повторов из-за цитат {s1.quote_retries}, "
              f"отброшено цитат {s1.dropped_quotes}")
        print(f"LLM набор: вызовов {s2.llm_calls}, повторов из-за цитат {s2.quote_retries}, "
              f"отброшено цитат {s2.dropped_quotes}")
        for line in (s1.log + s2.log):
            print(f"  ! {line}")
        if main_score.aspects:
            print("Полнота по чек-листу: " + ", ".join(f"{k}={v}" for k, v in main_score.aspects.items()))

    print(f"\nНе пойманы ({mode}):")
    for e in main_score.missed:
        print(f"  ✗ {(e['req_id'] or 'набор')[:40]:40} {e['criterion']:30} {e['description']}")
    if not main_score.missed:
        print("  нет")

    print("\nЛожные срабатывания (чистые требования и запрещённые проверки):")
    for v in main_score.false_positives:
        print(f"  ! {label(v)} [{v.source}] {v.criterion}: «{v.quote}»\n      {v.explanation}")
    if not main_score.false_positives:
        print("  нет")
    if brief:
        return doc, seg, scores, main_score

    print(f"\nЛишние находки уровня НАБОРА (вне эталона) — для ручного просмотра: {len(main_score.extra_set)}")
    for v in main_score.extra_set:
        print(f"  + {label(v):5} [{v.source}/{v.severity}] {v.criterion}: {v.location}\n"
              f"      «{v.quote}»\n      {v.explanation}")

    print(f"\nЛишние находки по требованиям (вне эталона): {len(main_score.extra_req)}")
    for v in main_score.extra_req:
        print(f"  + {label(v):7} [{v.source}] {v.criterion}: «{v.quote}»\n      {v.explanation}")

    if verbose:
        print("\nВсе находки:")
        for v in main_score.found:
            ref = f" → см. {v.see_also}" if v.see_also else ""
            print(f"  {v.id or ''} [{v.severity}/{v.source}] {v.location} | {v.criterion}{ref} | «{v.quote}»\n"
                  f"      {v.explanation}\n      → {v.fix_suggestion}")
            for o in v.occurrences:
                print(f"        • {o.location}: «{o.quote}»")
    return doc, seg, scores, main_score


if __name__ == "__main__":
    sys.exit(main())
