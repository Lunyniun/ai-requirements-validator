"""Данные для режима «Документ»: текст документа, разделы и позиции всех проверенных цитат.

Позиции считает код (quote_verify.locate) — внутри своего требования, иначе по всему тексту;
цитата, которую не удалось найти, отметки не получает.
"""

from __future__ import annotations

from typing import Any, Optional

from ..models import Requirement
from ..pipeline import AnalysisResult
from ..quote_verify import locate

SEV_RANK = {"critical": 3, "major": 2, "minor": 1}


def _span(quote: str, text: str, req: Optional[Requirement]) -> Optional[tuple[int, int]]:
    if not quote or len(quote.strip()) < 3:
        return None
    if req is not None and req.start is not None and req.end is not None:
        found = locate(quote, text, req.start, req.end)
        if found:
            return found
    return locate(quote, text)


def build(res: AnalysisResult) -> dict[str, Any]:
    text = res.doc.text
    reqs = {r.report_id: r for r in res.seg.requirements}
    marks: list[dict[str, Any]] = []

    for v in res.req_violations:
        if v.see_also:  # уже учтено нарушением набора
            continue
        span = _span(v.quote, text, reqs.get(v.requirement_id))
        if span:
            marks.append({"start": span[0], "end": span[1], "severity": v.severity, "criterion": v.criterion,
                          "req": v.requirement_id})

    links: list[dict[str, Any]] = []
    for v in res.set_violations:
        # в тексте — только противоречия; терминология и дубли цитируют короткие термины по всему документу
        if v.aspect or v.see_also or v.criterion != "противоречие":
            continue
        ends = []
        for o in v.occurrences:
            span = _span(o.quote, text, reqs.get(o.requirement_id))
            if span:
                marks.append({"start": span[0], "end": span[1], "severity": v.severity,
                              "criterion": v.criterion, "req": o.requirement_id, "set": v.id})
                ends.append({"req": o.requirement_id, "start": span[0], "end": span[1]})
        if v.criterion == "противоречие" and len(ends) >= 2:
            links.append({"id": v.id, "severity": v.severity, "ends": ends,
                          "explanation": v.explanation})

    marks.sort(key=lambda m: (m["start"], -SEV_RANK[m["severity"]]))
    return {
        "name": res.doc.name,
        "format": res.doc.format,
        "text": text,
        "sections": [{"start": s.start, "level": s.level, "label": s.label, "heading": s.heading}
                     for s in res.seg.sections],
        "requirements": [{"id": r.report_id, "start": r.start, "end": r.end, "section": r.section}
                         for r in res.seg.requirements],
        "marks": marks,
        "contradictions": links,
    }
