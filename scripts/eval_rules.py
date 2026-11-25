"""Сравнение находок rules.py с эталоном tests/fixtures/expected_defects.json.

Запуск: python scripts/eval_rules.py [путь_к_ТЗ] [-v]
По умолчанию — tests/fixtures/sample_requirements.pdf. Только для фикстуры с ID FR/NFR.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from validator import rules  # noqa: E402
from validator.loader import load_document  # noqa: E402
from validator.models import Violation  # noqa: E402
from validator.quote_verify import normalize  # noqa: E402
from validator.segmenter import segment  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
CLEAN_IDS = ["FR-01", "FR-03", "FR-06", "FR-08", "NFR-02", "NFR-07"]


def evaluate(path: Path) -> dict:
    expected = json.loads((FIX / "expected_defects.json").read_text(encoding="utf-8"))
    doc = load_document(path)
    seg = segment(doc)
    by_report = {r.report_id: r.doc_id for r in seg.requirements}
    found: list[Violation] = rules.check(doc, seg.requirements) + rules.check_set(doc, seg)

    def doc_id(v: Violation):
        return by_report.get(v.requirement_id) if v.requirement_id else None

    def matches(e: dict, v: Violation) -> bool:
        if e["criterion"] != v.criterion:
            return False
        if e["req_id"] is not None:
            return doc_id(v) == e["req_id"]
        if v.requirement_id is not None or not e.get("quote"):
            return False
        a, b = normalize(e["quote"]), normalize(v.quote)
        return a in b or b in a

    caught, missed = [], []
    used: set[int] = set()
    for e in expected:
        hits = [i for i, v in enumerate(found) if matches(e, v)]
        (caught if hits else missed).append(e)
        used.update(hits)

    clean_fp = [v for v in found if doc_id(v) in CLEAN_IDS]
    extra = [v for i, v in enumerate(found) if i not in used and doc_id(v) not in CLEAN_IDS]
    return {
        "doc": doc, "seg": seg, "found": found, "expected": expected,
        "caught": caught, "missed": missed, "clean_fp": clean_fp, "extra": extra, "doc_id": doc_id,
    }


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("path", nargs="?", type=Path, default=FIX / "sample_requirements.pdf")
    p.add_argument("-v", "--verbose", action="store_true", help="печатать все находки правил")
    args = p.parse_args()
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(errors="replace")  # type: ignore[attr-defined]

    r = evaluate(args.path)
    doc_id = r["doc_id"]
    n_req = sum(1 for v in r["found"] if v.requirement_id)
    print(f"Документ: {r['doc'].name}; требований: {len(r['seg'].requirements)}")
    print(f"Находок правил: {len(r['found'])} (по требованиям {n_req}, по набору {len(r['found']) - n_req})\n")

    total = len(r["expected"])
    print(f"Эталонные дефекты: поймано {len(r['caught'])} из {total} ({len(r['caught']) / total:.0%})")
    by_crit_total = Counter(e["criterion"] for e in r["expected"])
    by_crit_caught = Counter(e["criterion"] for e in r["caught"])
    for crit, n in by_crit_total.most_common():
        print(f"  {crit:32} {by_crit_caught[crit]:>2} / {n}")

    print("\nПойманы:")
    for e in r["caught"]:
        print(f"  ✓ {e['req_id'] or 'набор':7} {e['criterion']:30} {e['description']}")
    print("\nНе пойманы (задача LLM-проверок):")
    for e in r["missed"]:
        print(f"  ✗ {e['req_id'] or 'набор':7} {e['criterion']:30} {e['description']}")

    print(f"\nЛожные срабатывания на чистых требованиях ({', '.join(CLEAN_IDS)}): {len(r['clean_fp'])}")
    for v in r["clean_fp"]:
        print(f"  ! {doc_id(v)} {v.criterion}: «{v.quote}»")

    print(f"\nДополнительные находки (вне эталона, на дефектных требованиях): {len(r['extra'])}")
    for v in r["extra"]:
        print(f"  + {doc_id(v) or 'набор':7} {v.criterion:20} «{v.quote}»")

    if args.verbose:
        print("\nВсе находки:")
        for v in r["found"]:
            print(f"  [{v.severity}] {v.location} | {v.criterion} | «{v.quote}»\n      {v.explanation}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
