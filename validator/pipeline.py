"""Полный пайплайн проверки: загрузка → разбиение → правила → LLM по требованиям → набор → проверка цитат.

Отчёт по результату собирает report.py; здесь только вычисления. Прогресс — через callback.
"""

from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from . import __version__, checks_set, checks_single, rules
from .checks_set import AspectResult, SetCheckStats
from .checks_single import SingleCheckStats
from .criteria import SEVERITY_RANK
from .llm.base import LLMClient, LLMStats
from .loader import load_document
from .models import Document, SegmentationResult, Violation
from .quote_verify import locate, normalize
from .segmenter import segment

ROOT = Path(__file__).resolve().parents[1]

Progress = Callable[[str], None]


@dataclass
class AnalysisResult:
    path: Path
    doc: Document
    seg: SegmentationResult
    file_size: int
    sha256: str
    started_at: datetime
    duration_s: float
    provider: str
    requested_model: str
    agent_version: str
    req_violations: list[Violation]  # по требованиям (rules+LLM), с see_also на S-xx
    set_violations: list[Violation]  # уровень набора, S-01…
    aspects: list[AspectResult]
    llm_stats: LLMStats
    single_stats: SingleCheckStats
    set_stats: SetCheckStats
    final_dropped: int = 0  # нарушения, отброшенные финальной проверкой цитат
    merged_overlaps: int = 0
    log: list[str] = field(default_factory=list)
    user_notes: list[str] = field(default_factory=list)  # что пользователь отключил или скрыл (веб) — в паспорт

    @property
    def dropped_quotes(self) -> int:
        return self.single_stats.dropped_quotes + self.set_stats.dropped_quotes + self.final_dropped


SKIP_RU = {"pairs": "противоречия и дубликаты", "terminology": "терминология", "completeness": "полнота по чек-листу"}


def agent_version() -> str:
    """git describe --tags --always --dirty; без git — версия пакета."""
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=ROOT,
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return f"v{__version__} (git недоступен)"


def file_fingerprint(path: Path) -> tuple[int, str]:
    data = path.read_bytes()
    return len(data), hashlib.sha256(data).hexdigest()


def verify_final(doc: Document, violations: list[Violation], log: list[str]) -> tuple[list[Violation], int]:
    """Последний рубеж: цитата каждого нарушения должна находиться в документе. Пустая цитата допустима
    только у пропусков без подходящего раздела (location «Документ целиком»)."""
    kept, dropped = [], 0
    for v in violations:
        ok = locate(v.quote, doc.text) is not None if v.quote else v.location == "Документ целиком"
        if ok:
            v.occurrences = [o for o in v.occurrences if locate(o.quote, doc.text) is not None]
            kept.append(v)
        else:
            dropped += 1
            log.append(f"Финальная проверка: цитата не найдена, нарушение отброшено: "
                       f"{v.requirement_id or v.id} {v.criterion} «{v.quote}»")
    return kept, dropped


def collapse_overlaps(violations: list[Violation]) -> tuple[list[Violation], int]:
    """Одно требование + один критерий + одна цитата внутри другой → одно нарушение (более длинная цитата)."""
    out: list[Violation] = []
    merged = 0
    for v in violations:
        nv = normalize(v.quote)
        twin = next((w for w in out if w.requirement_id and w.requirement_id == v.requirement_id
                     and w.criterion == v.criterion and nv and (nv in normalize(w.quote) or normalize(w.quote) in nv)),
                    None)
        if twin is None:
            out.append(v)
            continue
        merged += 1
        if len(v.quote) > len(twin.quote):
            twin.quote, twin.location = v.quote, v.location
        if SEVERITY_RANK[v.severity] > SEVERITY_RANK[twin.severity]:
            twin.severity = v.severity
        if twin.source != v.source:
            twin.source = "rule+llm"
        twin.see_also = twin.see_also or v.see_also
    return out, merged


def link_set_duplicates(doc: Document, seg: SegmentationResult, req_vs: list[Violation],
                        set_vs: list[Violation]) -> int:
    """Нарушение набора без пары/аспекта (битая ссылка, TBD), цитата которого лежит в требовании, где LLM уже
    нашла тот же дефект (тот же критерий, пересекающиеся цитаты) → нарушение требования получает see_also."""
    linked = 0
    for sv in set_vs:
        if sv.aspect or sv.related_requirement_ids[1:] or not sv.quote or not sv.id:
            continue
        span = locate(sv.quote, doc.text)
        req = next((r for r in seg.requirements if span and r.start is not None and r.end is not None
                    and r.start <= span[0] < r.end), None)
        if req is None:
            continue
        ns = normalize(sv.quote)
        for v in req_vs:
            nv = normalize(v.quote)
            if (v.requirement_id == req.report_id and v.criterion == sv.criterion and not v.see_also
                    and nv and (ns in nv or nv in ns)):
                v.see_also = sv.id
                v.explanation = f"См. {sv.id}. {v.explanation}"
                if req.report_id not in sv.related_requirement_ids:
                    sv.related_requirement_ids.append(req.report_id)
                linked += 1
    return linked


def run(path: Path, llm: LLMClient, *, provider: str, model: str, progress: Optional[Progress] = None,
        events: Optional[Callable[[str, dict], None]] = None,
        skip_set_checks: frozenset[str] = frozenset()) -> AnalysisResult:
    """events(вид, данные) — необязательные структурированные события для живого прогресса (веб);
    CLI их не использует."""
    say = progress or (lambda _msg: None)
    emit = events or (lambda _kind, _data: None)

    def severities(found: dict[str, list]) -> dict[str, list[str]]:
        return {rid: [v.severity for v in vs] for rid, vs in found.items() if vs}
    t0 = time.perf_counter()
    started = datetime.now().astimezone()

    say("[1/6] Загрузка документа…")
    doc = load_document(path)
    size, sha = file_fingerprint(path)
    pages = f"{len(doc.pages)} стр." if doc.has_pages else doc.format.upper()
    say(f"      {doc.name}: {pages}, {len(doc.text)} символов")

    say("[2/6] Разбиение на требования…")
    seg = segment(doc, llm)
    say(f"      требований: {len(seg.requirements)}, разделов: {len(seg.sections)} (метод: {seg.method})")
    emit("requirements", {"items": [{"id": r.report_id, "text": r.text[:160]} for r in seg.requirements]})

    say("[3/6] Детерминированные правила…")
    rule_vs = rules.check(doc, seg.requirements)
    say(f"      находок правил: {len(rule_vs)}")
    by_rule: dict[str, list] = {}
    for v in rule_vs:
        by_rule.setdefault(v.requirement_id, []).append(v)
    emit("found", {"by_req": severities(by_rule)})

    say("[4/6] LLM-проверка каждого требования (ISO 29148 п.5.2.5, IEEE 830 п.4.3)…")
    single = checks_single.check(doc, seg, llm, on_batch=lambda i, n: say(f"      пачка {i}/{n}"),
                                 on_found=(lambda f: emit("found", {"by_req": severities(f)})) if events else None)
    merged = checks_single.merge_with_rules(rule_vs, single.violations, doc, seg)
    say(f"      нарушений по требованиям: {len(merged)}")

    say("[5/6] Проверка набора (ISO 29148 п.5.2.6): противоречия, терминология, полнота…")
    sres = checks_set.check(doc, seg, llm, merged, skip=skip_set_checks)
    say(f"      нарушений набора: {len(sres.violations)}")
    emit("set", {"count": len(sres.violations),
                 "contradictions": sum(v.criterion == "противоречие" for v in sres.violations)})

    say("[6/6] Финальная проверка цитат…")
    log: list[str] = []
    req_vs, n_overlap = collapse_overlaps(sres.single_violations)
    req_vs, d1 = verify_final(doc, req_vs, log)
    set_vs, d2 = verify_final(doc, sres.violations, log)
    link_set_duplicates(doc, seg, req_vs, set_vs)
    say(f"      отброшено: {d1 + d2}, объединено пересекающихся: {n_overlap}")

    order = {r.report_id: i for i, r in enumerate(seg.requirements)}
    req_vs.sort(key=lambda v: (order.get(v.requirement_id, 10**6), -SEVERITY_RANK[v.severity]))

    return AnalysisResult(
        path=path, doc=doc, seg=seg, file_size=size, sha256=sha, started_at=started,
        duration_s=time.perf_counter() - t0, provider=provider, requested_model=model,
        agent_version=agent_version(), req_violations=req_vs, set_violations=set_vs,
        aspects=sres.aspect_results, llm_stats=llm.stats, single_stats=single.stats, set_stats=sres.stats,
        final_dropped=d1 + d2, merged_overlaps=n_overlap,
        log=single.stats.log + sres.stats.log + log,
        user_notes=[f"не выполнялась проверка набора: {', '.join(SKIP_RU[k] for k in sorted(skip_set_checks))}"]
        if skip_set_checks else [],
    )
