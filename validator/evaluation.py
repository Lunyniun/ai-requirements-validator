"""Сравнение находок с эталоном tests/fixtures/expected_defects.json (инструмент разработки)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import checks_single, rules
from .llm.base import LLMClient
from .loader import load_document
from .models import Document, SegmentationResult, Violation
from .quote_verify import normalize
from .segmenter import segment

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
CLEAN_IDS = ["FR-01", "FR-03", "FR-06", "FR-08", "NFR-02", "NFR-07"]


def load_expected() -> list[dict]:
    return json.loads((FIXTURES / "expected_defects.json").read_text(encoding="utf-8"))


@dataclass
class Score:
    mode: str
    found: list[Violation]
    caught: list[dict] = field(default_factory=list)
    missed: list[dict] = field(default_factory=list)
    clean_fp: list[Violation] = field(default_factory=list)
    extra: list[Violation] = field(default_factory=list)
    single_stats: Optional[checks_single.SingleCheckStats] = None

    def recall(self, per_requirement: bool = False) -> tuple[int, int]:
        pick = (lambda e: e["req_id"] is not None) if per_requirement else (lambda e: True)
        caught = sum(1 for e in self.caught if pick(e))
        total = caught + sum(1 for e in self.missed if pick(e))
        return caught, total


def score(mode: str, found: list[Violation], seg: SegmentationResult, expected: list[dict]) -> Score:
    by_report = {r.report_id: r.doc_id for r in seg.requirements}

    def doc_id(v: Violation) -> Optional[str]:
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

    s = Score(mode=mode, found=found)
    used: set[int] = set()
    for e in expected:
        hits = [i for i, v in enumerate(found) if matches(e, v)]
        (s.caught if hits else s.missed).append(e)
        used.update(hits)
    s.clean_fp = [v for v in found if doc_id(v) in CLEAN_IDS]
    s.extra = [v for i, v in enumerate(found) if i not in used and doc_id(v) not in CLEAN_IDS]
    return s


def run(path: Path, modes: list[str], llm: Optional[LLMClient] = None) -> tuple[Document, SegmentationResult, dict[str, Score]]:
    expected = load_expected()
    doc = load_document(path)
    seg = segment(doc)
    out: dict[str, Score] = {}
    rule_vs = rules.check(doc, seg.requirements) + rules.check_set(doc, seg)
    if "rules" in modes:
        out["rules"] = score("rules", rule_vs, seg, expected)
    if "llm" in modes or "combined" in modes:
        if llm is None:
            raise ValueError("для режимов llm/combined нужен LLM-клиент")
        res = checks_single.check(doc, seg, llm)
        if "llm" in modes:
            out["llm"] = score("llm", res.violations, seg, expected)
            out["llm"].single_stats = res.stats
        if "combined" in modes:
            merged = checks_single.merge_with_rules(rule_vs, res.violations, doc, seg)
            out["combined"] = score("combined", merged, seg, expected)
            out["combined"].single_stats = res.stats
    return doc, seg, out


def by_report_doc_id(seg: SegmentationResult) -> dict[str, str]:
    return {r.report_id: r.doc_id for r in seg.requirements}
