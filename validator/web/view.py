"""Настройки отчёта в веб-интерфейсе: скрыть критерии, порог критичности, «не дефект».

Фильтр применяется к исходному AnalysisResult, сводку и вердикт пересчитывает тот же report.py,
что пишет отчёт (одна логика, без копии в браузере). Всё скрытое перечисляется в паспорте.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, Field

from ..models import Violation
from ..pipeline import AnalysisResult

SEV_RANK = {"minor": 1, "major": 2, "critical": 3}
MIN_RU = {"major": "существенные и критичные", "critical": "только критичные"}


class ViewSettings(BaseModel):
    hide_criteria: list[str] = Field(default_factory=list)
    min_severity: Literal["minor", "major", "critical"] = "minor"
    dismissed: list[str] = Field(default_factory=list, description="ключи нарушений, отмеченных «не дефект»")

    @property
    def is_default(self) -> bool:
        return not self.hide_criteria and self.min_severity == "minor" and not self.dismissed


def violation_key(v: Violation) -> str:
    """Устойчивый ключ нарушения: S-xx у набора, «требование|критерий|цитата» у требования."""
    if not v.requirement_id and v.id:
        return v.id
    return f"{v.requirement_id}|{v.criterion}|{v.quote}"


def apply(res: AnalysisResult, settings: ViewSettings) -> AnalysisResult:
    if settings.is_default:
        return res
    hidden = set(settings.hide_criteria)
    dismissed = set(settings.dismissed)
    min_rank = SEV_RANK[settings.min_severity]

    def keep(v: Violation) -> bool:
        return v.criterion not in hidden and SEV_RANK[v.severity] >= min_rank and violation_key(v) not in dismissed

    set_vs = [v for v in res.set_violations if keep(v)]
    removed_set = {v.id for v in res.set_violations if v.id} - {v.id for v in set_vs}
    # нарушение требования, учтённое в снятой записи набора (see_also=S-xx), уходит вместе с ней
    req_vs = [v for v in res.req_violations if keep(v) and not (v.see_also and v.see_also in removed_set)]
    aspects = [replace(a, violation=a.violation if a.violation is None or a.violation.id not in removed_set
                       else None) for a in res.aspects]

    notes = list(res.user_notes)
    if hidden:
        notes.append(f"скрыты критерии: {', '.join(sorted(hidden))}")
    if min_rank > 1:
        notes.append(f"показаны {MIN_RU[settings.min_severity]}")
    gone = [v for v in res.req_violations + res.set_violations if violation_key(v) in dismissed]
    if gone:
        names = [v.id if not v.requirement_id and v.id else f"{v.requirement_id} ({v.criterion})" for v in gone]
        notes.append(f"отмечено «не дефект»: {len(gone)} — {', '.join(names)}")
    return replace(res, req_violations=req_vs, set_violations=set_vs, aspects=aspects, user_notes=notes)
