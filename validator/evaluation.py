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
from .quote_verify import locate, normalize
from .rules import fold
from .segmenter import segment

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
HOLDOUT = FIXTURES / "holdout"
CLEAN_IDS = ["FR-01", "FR-03", "FR-06", "FR-08", "NFR-02", "NFR-07"]


def load_expected() -> list[dict]:
    return json.loads((FIXTURES / "expected_defects.json").read_text(encoding="utf-8"))


@dataclass
class Gold:
    """Эталон документа. Ключ требования — ID в документе или фрагмент его текста."""

    defects: list[dict]  # req_id: ключ требования (None — дефект набора)
    clean: list[str]
    must_not: list[dict] = field(default_factory=list)
    n_requirements: Optional[int] = None


def load_gold(path: Path) -> Gold:
    path = Path(path)
    if path.parent.resolve() == HOLDOUT.resolve():
        data = json.loads((HOLDOUT / "expected_defects.json").read_text(encoding="utf-8"))[path.name]
        defects = [{**d, "req_id": d["req"], "related_req_ids": d.get("related", [])} for d in data["defects"]]
        return Gold(defects, data["clean"], data.get("must_not", []), data.get("n_requirements"))
    return Gold(load_expected(), CLEAN_IDS, [], 26)


def resolve(key: Optional[str], doc: Document, seg: SegmentationResult) -> Optional[str]:
    """Ключ эталона → report_id: ID в документе или требование, в тексте которого есть фрагмент."""
    if not key:
        return None
    for r in seg.requirements:
        if r.doc_id == key:
            return r.report_id
    nk = normalize(key)
    for r in seg.requirements:
        if nk and nk in normalize(r.text):
            return r.report_id
    span = locate(key, doc.text)
    if span:
        for r in seg.requirements:
            if r.start is not None and r.end is not None and r.start <= span[0] < r.end:
                return r.report_id
    return None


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
    forbidden: list[Violation] = field(default_factory=list)  # срабатывания из must_not
    n_found: int = 0
    n_expected: Optional[int] = None
    unresolved: list[str] = field(default_factory=list)  # ключи эталона, не найденные среди требований

    @property
    def false_positives(self) -> list[Violation]:
        return self.clean_fp + self.forbidden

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


def score(mode: str, found: list[Violation], seg: SegmentationResult, gold: Gold, doc: Document) -> Score:
    rid_cache: dict[str, Optional[str]] = {}

    def rid(key: Optional[str]) -> Optional[str]:
        if key is None:
            return None
        if key not in rid_cache:
            rid_cache[key] = resolve(key, doc, seg)
        return rid_cache[key]

    def matches(e: dict, v: Violation) -> bool:
        if e["criterion"] != v.criterion:
            return False
        if e["req_id"] is not None:
            target = rid(e["req_id"])
            if target is None:
                return False
            if v.requirement_id is None and v.criterion == "противоречие":
                # пара набора S-xx: в отчёте показана у обоих требований (статус ❌, ссылка на S-xx)
                return target in v.related_requirement_ids
            return v.requirement_id == target
        if v.requirement_id is not None:
            return False
        if e.get("match"):
            hay = fold(" ".join([v.aspect or "", v.explanation, v.quote, v.location]))
            return any(fold(k) in hay for k in e["match"])
        if e.get("quote"):
            a, b = normalize(e["quote"]), normalize(v.quote)
            return bool(b) and (a in b or b in a)
        return False

    expected_pairs = {
        frozenset((rid(e["req_id"]), rid(r))) for e in gold.defects if e["criterion"] == "противоречие"
        for r in e.get("related_req_ids", [])
    }
    clean_rids = {rid(k) for k in gold.clean} - {None}

    s = Score(mode=mode, found=found, n_found=len(seg.requirements), n_expected=gold.n_requirements)
    s.unresolved = [k for k in dict.fromkeys([e["req_id"] for e in gold.defects if e["req_id"]] + gold.clean)
                    if rid(k) is None]
    used: set[int] = set()
    for e in gold.defects:
        hits = [i for i, v in enumerate(found) if matches(e, v)]
        (s.caught if hits else s.missed).append(e)
        used.update(hits)
    for i, v in enumerate(found):
        if v.requirement_id is None and v.criterion == "противоречие":
            if frozenset(v.related_requirement_ids) in expected_pairs:
                used.add(i)
    banned = {m["criterion"] for m in gold.must_not}
    s.forbidden = [v for v in found if v.requirement_id is None and v.criterion in banned]
    s.clean_fp = [v for v in found if v.requirement_id in clean_rids and not v.see_also]
    s.extra = [v for i, v in enumerate(found)
               if i not in used and v.requirement_id not in clean_rids and not v.see_also and v not in s.forbidden]
    return s


def run(path: Path, modes: list[str], llm: Optional[LLMClient] = None) -> tuple[Document, SegmentationResult, dict[str, Score]]:
    """modes ⊆ {rules, llm, combined}.
    rules    — правила по требованиям + детерминированные проверки набора;
    llm      — LLM по требованиям + проверка набора (вкл. детерминированную);
    combined — слияние rules+llm по требованиям + проверка набора с дедупликацией (итог агента)."""
    gold = load_gold(path)
    doc = load_document(path)
    seg = segment(doc, llm)
    out: dict[str, Score] = {}
    rule_vs = rules.check(doc, seg.requirements)
    if "rules" in modes:
        det = checks_set.check(doc, seg, None)
        out["rules"] = score("rules", rule_vs + det.violations, seg, gold, doc)
    if "llm" in modes or "combined" in modes:
        if llm is None:
            raise ValueError("для режимов llm/combined нужен LLM-клиент")
        single = checks_single.check(doc, seg, llm)
        if "llm" in modes:
            sres = checks_set.check(doc, seg, llm, single.violations)
            sc = score("llm", sres.single_violations + sres.violations, seg, gold, doc)
            sc.single_stats, sc.set_stats, sc.aspects = single.stats, sres.stats, sres.aspects
            out["llm"] = sc
        if "combined" in modes:
            merged = checks_single.merge_with_rules(rule_vs, single.violations, doc, seg)
            sres = checks_set.check(doc, seg, llm, merged)
            sc = score("combined", sres.single_violations + sres.violations, seg, gold, doc)
            sc.single_stats, sc.set_stats, sc.aspects = single.stats, sres.stats, sres.aspects
            out["combined"] = sc
    return doc, seg, out


def by_report_doc_id(seg: SegmentationResult) -> dict[str, str]:
    return {r.report_id: r.doc_id for r in seg.requirements}
