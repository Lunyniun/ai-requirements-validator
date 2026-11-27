"""LLM-проверка каждого требования: ISO/IEC/IEEE 29148:2018 п.5.2.5, IEEE 830-1998 п.4.3.

- Требования уходят пачками по 5–8 вместе с контекстом: заголовок документа, список разделов,
  глоссарий и «связанные требования» из других пачек (похожие по словам — для поиска противоречий).
- Ответ строго по схеме; если в ответе нет какого-то req_id — повтор (через validate= в LLM-клиенте).
- Каждая цитата ищется (quote_verify.locate) в тексте ИМЕННО своего требования. Не найдена —
  один повтор пачки с перечислением ошибок; после него ненайденные цитаты отбрасываются и
  учитываются в stats.dropped_quotes (для паспорта отчёта).
- criterion нормализуется к фиксированному списку, severity и standard_ref задаёт код.
- merge_with_rules(): совпавшие находки правил и LLM (тот же критерий, пересекающиеся цитаты)
  сливаются в одну с source="rule+llm".
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from .criteria import CRITERIA, SEVERITY, STANDARD_REF, max_severity, normalize_criterion
from .llm.base import LLMClient
from .models import Document, Requirement, SegmentationResult, Violation
from .quote_verify import locate
from .rules import fold, requirement_location

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"
BATCH_MAX = 8
RELATED_PER_REQ = 2
RELATED_MAX = 8
GLOSSARY_MAX_CHARS = 2500
SECTIONS_MAX = 80

_GLOSSARY_TITLE_RE = re.compile(r"термин|определени|глоссари|сокращени|glossary|definition|abbreviation", re.I)
_WORD_RE = re.compile(r"[a-zа-я0-9]{4,}")


# ---------------------------------------------------------------- схема ответа LLM


class LLMViolation(BaseModel):
    criterion: str = Field(..., description="Один из критериев списка")
    severity: str = Field("major", description="critical | major | minor")
    quote: str = Field(..., description="Дословный фрагмент текста этого требования, 3–15 слов")
    explanation: str = Field(..., description="В чём дефект и почему мешает реализации/тестированию")
    fix_suggestion: str = Field("", description="Переформулировка требования целиком с измеримыми критериями")


class ReqVerdict(BaseModel):
    req_id: str
    status: str = Field("OK", description="OK — дефектов нет, DEFECTS — есть")
    violations: list[LLMViolation] = Field(default_factory=list)


class BatchResponse(BaseModel):
    results: list[ReqVerdict]


# ---------------------------------------------------------------- результат


@dataclass
class SingleCheckStats:
    batches: int = 0
    requirements: int = 0
    quote_retries: int = 0  # пачек, повторённых из-за ненайденных цитат
    dropped_quotes: int = 0  # цитат, отброшенных после повтора
    dropped_criteria: int = 0  # нарушений с нераспознанным критерием
    log: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.log.append(msg)
        log.warning(msg)


@dataclass
class SingleCheckResult:
    violations: list[Violation]
    statuses: dict[str, str]  # report_id -> OK | DEFECTS
    stats: SingleCheckStats


# ---------------------------------------------------------------- пачки и контекст


def make_batches(reqs: list[Requirement], max_size: int = BATCH_MAX) -> list[list[Requirement]]:
    """Пачки ≤ max_size примерно равного размера (26 → 7, 7, 7, 5), в порядке документа."""
    if not reqs:
        return []
    k = math.ceil(len(reqs) / max_size)
    size = math.ceil(len(reqs) / k)
    return [reqs[i : i + size] for i in range(0, len(reqs), size)]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "").replace("__", "")).strip()


def document_title(doc: Document, seg: SegmentationResult) -> str:
    lead = []
    for s in seg.sections:
        if s.number:
            break
        lead.append(s.title)
    return " — ".join(lead[:2]) if lead else doc.name


def glossary_text(doc: Document, seg: SegmentationResult) -> tuple[Optional[str], str]:
    """(заголовок раздела, текст) глоссария или (None, '')."""
    for i, s in enumerate(seg.sections):
        if _GLOSSARY_TITLE_RE.search(s.title):
            end = len(doc.text)
            for nxt in seg.sections[i + 1 :]:
                if nxt.level <= s.level:
                    end = nxt.start
                    break
            body = doc.text[s.start : end].split("\n", 1)[-1]
            lines = [_clean(ln) for ln in body.splitlines() if ln.strip()]
            return s.label, "\n".join(lines)[:GLOSSARY_MAX_CHARS]
    return None, ""


def build_context(doc: Document, seg: SegmentationResult) -> str:
    parts = [f"Документ: «{document_title(doc, seg)}» (файл {doc.name})"]
    if seg.sections:
        lines = ["  " * (s.level - 1) + s.label for s in seg.sections[:SECTIONS_MAX]]
        parts.append("Разделы документа (других разделов нет):\n" + "\n".join(lines))
    label, gloss = glossary_text(doc, seg)
    if gloss:
        parts.append(f"Глоссарий (раздел «{label}»):\n{gloss}")
    return "\n\n".join(parts)


def _stem_sets(reqs: list[Requirement], prefix: int = 5) -> dict[str, set[str]]:
    raw = {r.report_id: {w[:prefix] for w in _WORD_RE.findall(fold(r.text))} for r in reqs}
    freq = Counter(s for stems in raw.values() for s in stems)
    common = {s for s, n in freq.items() if n > max(2, 0.35 * len(reqs))}
    return {rid: stems - common for rid, stems in raw.items()}


def related_requirements(
    batch: list[Requirement], all_reqs: list[Requirement], stems: dict[str, set[str]], loose: bool = False
) -> list[Requirement]:
    """Похожие требования из других пачек (общие значимые слова) — для поиска противоречий."""
    in_batch = {r.report_id for r in batch}
    picked: dict[str, float] = {}
    for r in batch:
        a = stems.get(r.report_id, set())
        scored = []
        for other in all_reqs:
            if other.report_id in in_batch:
                continue
            b = stems.get(other.report_id, set())
            common = len(a & b)
            # loose (смешанный режим): короткие формулировки без ID («Целое число тенге, обе границы включены»)
            # связываются и по одному общему корню
            need = 1 if loose and min(len(a), len(b)) <= 6 else 2
            if common >= need and a and b:
                score = common / min(len(a), len(b))
                if score >= (0.15 if need == 1 else 0.3):
                    scored.append((score, other.report_id))
        for score, rid in sorted(scored, reverse=True)[:RELATED_PER_REQ]:
            picked[rid] = max(picked.get(rid, 0.0), score)
    order = {r.report_id: i for i, r in enumerate(all_reqs)}
    top = sorted(picked, key=lambda rid: -picked[rid])[:RELATED_MAX]
    return [all_reqs[order[rid]] for rid in sorted(top, key=order.__getitem__)]


def _req_line(r: Requirement) -> str:
    meta = [f"раздел: {r.section}"] if r.section else []
    if r.page:
        meta.append(f"стр. {r.page}")
    if "Колонки таблицы" in r.attributes:  # строка таблицы параметров (смешанный режим)
        meta.append(f"строка таблицы, колонки: {r.attributes['Колонки таблицы']}")
    return f"[{r.report_id}]" + (f" ({'; '.join(meta)})" if meta else "") + f" {r.text}"


def build_user_prompt(context: str, batch: list[Requirement], related: list[Requirement]) -> str:
    parts = [context]
    if related:
        parts.append(
            "Связанные требования из других частей документа — только для поиска противоречий; "
            "их НЕ проверяй и НЕ цитируй:\n" + "\n".join(_req_line(r) for r in related)
        )
    ids = ", ".join(r.report_id for r in batch)
    parts.append(f"Требования для проверки ({len(batch)}):\n" + "\n".join(_req_line(r) for r in batch))
    parts.append(f'Верни {{"results": [...]}} — ровно {len(batch)} элементов, req_id: {ids}.')
    return "\n\n".join(parts)


# ---------------------------------------------------------------- обработка ответа


def _rid(value: str) -> str:
    return value.strip().strip("[]").strip()


def _missing_ids_validator(batch: list[Requirement]):
    expected = [r.report_id for r in batch]

    def validate(data: dict[str, Any]) -> Optional[str]:
        got = {_rid(r["req_id"]) for r in data.get("results", [])}
        missing = [rid for rid in expected if rid not in got]
        if missing:
            return (
                f"в results нет требований: {', '.join(missing)}. "
                f"Верни по одному элементу на КАЖДОЕ требование: {', '.join(expected)}."
            )
        return None

    return validate


def _strip_quote(q: str) -> str:
    q = _clean(q)
    q = re.sub(r"^[«\"'“„]+|[»\"'”]+$", "", q)
    return q.strip(" .…").strip()


def _locate_in_req(doc: Document, req: Requirement, quote: str) -> Optional[tuple[int, int]]:
    if req.start is not None and req.end is not None:
        return locate(quote, doc.text, req.start, req.end)
    span = locate(quote, req.text)
    return span


def _exact_quote(doc: Document, req: Requirement, span: tuple[int, int]) -> str:
    src = doc.text if req.start is not None else req.text
    return _clean(src[span[0] : span[1]]).strip(" ,;:")


def _process(
    data: dict[str, Any], batch: list[Requirement], doc: Document, stats: SingleCheckStats
) -> tuple[dict[str, list[Violation]], dict[str, list[str]]]:
    """→ (нарушения по req_id, ненайденные цитаты по req_id)."""
    by_id = {r.report_id: r for r in batch}
    found: dict[str, list[Violation]] = {rid: [] for rid in by_id}
    bad: dict[str, list[str]] = {}
    for verdict in data.get("results", []):
        rid = _rid(verdict["req_id"])
        req = by_id.get(rid)
        if req is None:
            continue
        for v in verdict.get("violations", []):
            crit = normalize_criterion(v["criterion"])
            if crit is None:
                stats.dropped_criteria += 1
                stats.note(f"{rid}: нераспознанный критерий «{v['criterion']}» — нарушение отброшено")
                continue
            quote = _strip_quote(v["quote"])
            span = _locate_in_req(doc, req, quote) if quote else None
            if span is None:
                bad.setdefault(rid, []).append(v["quote"])
                continue
            found[rid].append(Violation(
                requirement_id=rid,
                criterion=crit,  # type: ignore[arg-type]
                standard_ref=STANDARD_REF[crit],
                severity=SEVERITY[crit],  # type: ignore[arg-type]
                quote=_exact_quote(doc, req, span),
                location=requirement_location(req),
                explanation=_clean(v["explanation"]),
                fix_suggestion=_clean(v.get("fix_suggestion") or "") or "Переформулируйте требование с измеримым критерием приёмки.",
                source="llm",
            ))
    return found, bad


def _quote_feedback(bad: dict[str, list[str]]) -> str:
    lines = [f"- [{rid}] «{q}»" for rid, qs in bad.items() for q in qs]
    return (
        "\n\nВНИМАНИЕ. В предыдущей попытке эти цитаты НЕ найдены в тексте своих требований:\n"
        + "\n".join(lines)
        + "\nКаждая quote должна быть скопирована из текста ИМЕННО этого требования символ в символ "
        "(3–15 слов, без многоточий и перефразирования). Проверь требования заново и верни полный ответ."
    )


def _dedupe(violations: list[Violation]) -> list[Violation]:
    seen: set[tuple] = set()
    out = []
    for v in violations:
        key = (v.requirement_id, v.criterion, v.quote.lower())
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


# ---------------------------------------------------------------- публичный API


def check(doc: Document, seg: SegmentationResult, llm: LLMClient,
          on_batch: Optional[Callable[[int, int], None]] = None,
          on_found: Optional[Callable[[dict[str, list[Violation]]], None]] = None) -> SingleCheckResult:
    """LLM-проверка всех требований документа (source='llm'). on_batch(i, n) — прогресс по пачкам,
    on_found(найденное в пачке) — для живого прогресса в веб-интерфейсе."""
    system = (PROMPTS_DIR / "single.md").read_text(encoding="utf-8")
    context = build_context(doc, seg)
    # смешанный режим: короткие формулировки без ID («Целое число тенге, обе границы включены») делят с
    # требованиями части A только корни («целый/целое», «включительно/включены») — основа 4 буквы
    stems = _stem_sets(seg.requirements, prefix=4 if seg.method == "mixed" else 5)
    stats = SingleCheckStats(requirements=len(seg.requirements))
    per_req: dict[str, list[Violation]] = {}

    batches = make_batches(seg.requirements)
    done = [0]
    progress_lock = threading.Lock()

    def run_batch(batch: list[Requirement]) -> tuple[dict[str, list[Violation]], SingleCheckStats]:
        """Одна пачка со своими счётчиками (пачки идут параллельно, счётчики сливаются после)."""
        st = SingleCheckStats(batches=1)
        user = build_user_prompt(context, batch, related_requirements(batch, seg.requirements, stems,
                                                                         loose=seg.method == "mixed"))
        validate = _missing_ids_validator(batch)

        data = llm.generate_json(system, user, BatchResponse, validate=validate)
        found, bad = _process(data, batch, doc, st)

        if bad:
            st.quote_retries += 1
            st.note(
                f"Пачка {batch[0].report_id}…{batch[-1].report_id}: цитаты не найдены "
                f"({sum(map(len, bad.values()))} шт.) — повтор"
            )
            data2 = llm.generate_json(system, user + _quote_feedback(bad), BatchResponse, validate=validate)
            found2, bad2 = _process(data2, batch, doc, st)
            for rid in bad:  # для проблемных требований берём ответ повтора
                found[rid] = found2.get(rid, [])
                for q in bad2.get(rid, []):
                    st.dropped_quotes += 1
                    st.note(f"{rid}: цитата не найдена в тексте требования после повтора, отброшена: «{q}»")
        if on_batch or on_found:
            with progress_lock:
                done[0] += 1
                if on_found:
                    on_found(found)
                if on_batch:
                    on_batch(done[0], len(batches))
        return found, st

    for found, st in llm.map(run_batch, batches):
        per_req.update(found)
        stats.batches += st.batches
        stats.quote_retries += st.quote_retries
        stats.dropped_quotes += st.dropped_quotes
        stats.dropped_criteria += st.dropped_criteria
        stats.log.extend(st.log)

    violations = _dedupe([v for r in seg.requirements for v in per_req.get(r.report_id, [])])
    statuses = {r.report_id: ("DEFECTS" if per_req.get(r.report_id) else "OK") for r in seg.requirements}
    return SingleCheckResult(violations=violations, statuses=statuses, stats=stats)


def _span(doc: Document, seg: SegmentationResult, v: Violation) -> Optional[tuple[int, int]]:
    req = next((r for r in seg.requirements if r.report_id == v.requirement_id), None)
    if req is not None and req.start is not None and req.end is not None:
        return locate(v.quote, doc.text, req.start, req.end)
    return locate(v.quote, doc.text)


def merge_with_rules(
    rule_violations: list[Violation],
    llm_violations: list[Violation],
    doc: Document,
    seg: SegmentationResult,
) -> list[Violation]:
    """Объединяет находки правил и LLM. Тот же требование+критерий и пересекающиеся цитаты →
    одно нарушение source='rule+llm' (цитата правила, более подробное объяснение, рекомендация LLM,
    максимальная серьёзность). Остальные сохраняются как есть."""
    llm_spans = [_span(doc, seg, v) for v in llm_violations]
    used: set[int] = set()
    merged: list[Violation] = []
    for rv in rule_violations:
        rs = _span(doc, seg, rv)
        partners = [
            i for i, lv in enumerate(llm_violations)
            if lv.requirement_id == rv.requirement_id and lv.criterion == rv.criterion
            and rs is not None and llm_spans[i] is not None
            and rs[0] < llm_spans[i][1] and llm_spans[i][0] < rs[1]
        ]
        if not partners:
            merged.append(rv)
            continue
        lv = llm_violations[partners[0]]
        used.update(partners)
        merged.append(rv.model_copy(update={
            "source": "rule+llm",
            "explanation": lv.explanation if len(lv.explanation) > len(rv.explanation) else rv.explanation,
            "fix_suggestion": lv.fix_suggestion or rv.fix_suggestion,
            "severity": max_severity(rv.severity, lv.severity),
        }))
    merged += [lv for i, lv in enumerate(llm_violations) if i not in used]

    order = {r.report_id: i for i, r in enumerate(seg.requirements)}
    crit_order = {c: i for i, c in enumerate(CRITERIA)}
    merged.sort(key=lambda v: (order.get(v.requirement_id or "", len(order)), crit_order[v.criterion]))
    return merged
