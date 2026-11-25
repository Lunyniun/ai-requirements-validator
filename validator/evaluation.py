"""Сравнение находок с эталоном tests/fixtures/expected_defects.json (инструмент разработки).

Сопоставление:
- дефект требования (req_id задан) — та же пара (ID документа, критерий);
- дефект набора с цитатой — нарушение набора того же критерия, цитаты пересекаются;
- дефект набора с ключевыми словами `match` — нарушение набора того же критерия, в аспекте/объяснении/
  месте/цитате которого есть любое из слов.
Нарушения шага 6 со ссылкой see_also на нарушение набора — не отдельные находки (не считаются дважды).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import checks_set, checks_single, rules
from .llm.base import LLMClient
from .loader import load_document
from .models import Document, SegmentationResult, Violation
from .quote_verify import normalize
from .rules import fold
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
    set_stats: Optional[checks_set.SetCheckStats] = None
    aspects: dict[str, str] = field(default_factory=dict)

    def recall(self, scope: str = "all") -> tuple[int, int]:
        """scope: all | req | set"""
        def pick(e: dict) -> bool:
            return scope == "all" or (scope == "req") == (e["req_id"] is not None)

        caught = sum(1 for e in self.caught if pick(e))
        total = caught + sum(1 for e in self.missed if pick(e))
        return caught, total

    @property
    def counted(self) -> list[Violation]:
        """Находки без ссылок see_also — то, что попадёт в число нарушений отчёта."""
        return [v for v in self.found if not v.see_also]

    @property
    def extra_req(self) -> list[Violation]:
        return [v for v in self.extra if v.requirement_id]

    @property
    def extra_set(self) -> list[Violation]:
        return [v for v in self.extra if not v.requirement_id]


def score(mode: str, found: list[Violation], seg: SegmentationResult, expected: list[dict]) -> Score:
    by_report = {r.report_id: r.doc_id for r in seg.requirements}

    def doc_id(v: Violation) -> Optional[str]:
        return by_report.get(v.requirement_id) if v.requirement_id else None

    def matches(e: dict, v: Violation) -> bool:
        if e["criterion"] != v.criterion:
            return False
        if e["req_id"] is not None:
            return doc_id(v) == e["req_id"]
        if v.requirement_id is not None:
            return False
        if e.get("match"):
            hay = fold(" ".join([v.aspect or "", v.explanation, v.quote, v.location]))
            return any(fold(k) in hay for k in e["match"])
        if e.get("quote"):
            a, b = normalize(e["quote"]), normalize(v.quote)
            return bool(b) and (a in b or b in a)
        return False

    # пары эталонных противоречий (FR-05↔NFR-05 …) — нарушение набора по такой паре не «лишнее»
    expected_pairs = {
        frozenset((e["req_id"], r)) for e in expected if e["criterion"] == "противоречие"
        for r in e.get("related_req_ids", [])
    }

    s = Score(mode=mode, found=found)
    used: set[int] = set()
    for e in expected:
        hits = [i for i, v in enumerate(found) if matches(e, v)]
        (s.caught if hits else s.missed).append(e)
        used.update(hits)
    for i, v in enumerate(found):
        if v.requirement_id is None and v.criterion == "противоречие":
            ids = frozenset(by_report.get(r) for r in v.related_requirement_ids)
            if ids in expected_pairs:
                used.add(i)
    s.clean_fp = [v for v in found if doc_id(v) in CLEAN_IDS and not v.see_also]
    s.extra = [v for i, v in enumerate(found)
               if i not in used and doc_id(v) not in CLEAN_IDS and not v.see_also]
    return s


def run(path: Path, modes: list[str], llm: Optional[LLMClient] = None) -> tuple[Document, SegmentationResult, dict[str, Score]]:
    """modes ⊆ {rules, llm, combined}.
    rules    — правила по требованиям + детерминированные проверки набора;
    llm      — LLM по требованиям + проверка набора (вкл. детерминированную);
    combined — слияние rules+llm по требованиям + проверка набора с дедупликацией (итог агента)."""
    expected = load_expected()
    doc = load_document(path)
    seg = segment(doc)
    out: dict[str, Score] = {}
    rule_vs = rules.check(doc, seg.requirements)
    if "rules" in modes:
        det = checks_set.check(doc, seg, None)
        out["rules"] = score("rules", rule_vs + det.violations, seg, expected)
    if "llm" in modes or "combined" in modes:
        if llm is None:
            raise ValueError("для режимов llm/combined нужен LLM-клиент")
        single = checks_single.check(doc, seg, llm)
        if "llm" in modes:
            sres = checks_set.check(doc, seg, llm, single.violations)
            sc = score("llm", sres.single_violations + sres.violations, seg, expected)
            sc.single_stats, sc.set_stats, sc.aspects = single.stats, sres.stats, sres.aspects
            out["llm"] = sc
        if "combined" in modes:
            merged = checks_single.merge_with_rules(rule_vs, single.violations, doc, seg)
            sres = checks_set.check(doc, seg, llm, merged)
            sc = score("combined", sres.single_violations + sres.violations, seg, expected)
            sc.single_stats, sc.set_stats, sc.aspects = single.stats, sres.stats, sres.aspects
            out["combined"] = sc
    return doc, seg, out


def by_report_doc_id(seg: SegmentationResult) -> dict[str, str]:
    return {r.report_id: r.doc_id for r in seg.requirements}
