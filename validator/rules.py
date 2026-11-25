"""Детерминированные проверки без LLM. Каждая находка — Violation(source="rule") с точной
цитатой-фрагментом из документа, местом (ID, раздел, страница), критерием и ссылкой на стандарт.

Проверки отдельных требований — check(doc, requirements):
  • размытые/непроверяемые слова (data/rules_vague.txt)            → неоднозначность / непроверяемость
  • «и/или» (and/or)                                               → неоднозначность
  • несколько обязательств, перечень ≥3 функций                    → неатомарность
  • TBD / TBA / «уточняется» / «будет определено» / ???             → неполнота
  • технологии и решения реализации (data/rules_impl.txt)          → проектное решение
  • показатели производительности/надёжности без чисел с единицами → непроверяемость
Проверки уровня набора (для checks_set) — check_set(doc, seg):
  • ссылки на несуществующие разделы                               → неполнота (Complete / Traceable)
  • TBD вне требований (допущения, ограничения и т.п.)             → неполнота
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from .models import NO_DOC_ID, Document, Requirement, SegmentationResult, Violation
from .quote_verify import locate

DATA_DIR = Path(__file__).parent / "data"

# ---------------------------------------------------------------- критерии и ссылки на стандарты

C_AMBIGUOUS = "неоднозначность"
C_UNVERIFIABLE = "непроверяемость"
C_SINGULAR = "неатомарность"
C_INCOMPLETE = "неполнота"
C_DESIGN = "проектное решение"

REF_UNAMBIGUOUS = "ISO/IEC/IEEE 29148:2018 п.5.2.5 (Unambiguous); IEEE 830-1998 п.4.3.2"
REF_VERIFIABLE = "ISO/IEC/IEEE 29148:2018 п.5.2.5 (Verifiable); IEEE 830-1998 п.4.3.6"
REF_SINGULAR = "ISO/IEC/IEEE 29148:2018 п.5.2.5 (Singular)"
REF_COMPLETE = "ISO/IEC/IEEE 29148:2018 п.5.2.5 (Complete); IEEE 830-1998 п.4.3.3"
REF_APPROPRIATE = "ISO/IEC/IEEE 29148:2018 п.5.2.5 (Appropriate); IEEE 830-1998 п.4.7"
REF_SET_COMPLETE = "ISO/IEC/IEEE 29148:2018 п.5.2.6 (Complete); IEEE 830-1998 п.4.3.3"
REF_SET_TRACEABLE = "ISO/IEC/IEEE 29148:2018 п.5.2.6 (Complete); IEEE 830-1998 п.4.3.8 (Traceable)"

# ---------------------------------------------------------------- нормализация (с сохранением длины)


def fold(text: str) -> str:
    """Нижний регистр и ё→е без изменения длины строки (позиции совпадают с исходником)."""
    out = []
    for ch in text:
        low = ch.lower()
        out.append(low if len(low) == 1 else ch)
    return "".join(out).replace("ё", "е")


# ---------------------------------------------------------------- словари


@dataclass(frozen=True)
class _Entry:
    pattern: str
    regex: re.Pattern
    kind: str  # vague / weak / open / nonum  или категория реализации
    severity: str = "major"


def _compile(pattern: str) -> re.Pattern:
    if pattern.startswith("re:"):
        return re.compile(pattern[3:])
    parts = []
    for token in pattern.split():
        star = token.endswith("*")
        body = re.escape(fold(token.rstrip("*")))
        parts.append(body + (r"\w*" if star else ""))
    last = pattern.split()[-1]
    suffix = r"(?!\w)" if (last.endswith("*") or last[-1].isalnum()) else ""
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + suffix)


def _load_dict(name: str) -> list[_Entry]:
    entries: list[_Entry] = []
    for raw in (DATA_DIR / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c.strip() for c in line.split(" | ")]  # « | » с пробелами — разделитель колонок
        if len(cols) < 2:
            raise ValueError(f"{name}: неверная строка словаря: {raw!r}")
        severity = cols[2] if len(cols) > 2 and cols[2] else "major"
        entries.append(_Entry(cols[0], _compile(cols[0]), cols[1], severity))
    return entries


@lru_cache(maxsize=None)
def vague_entries() -> tuple[_Entry, ...]:
    return tuple(_load_dict("rules_vague.txt"))


@lru_cache(maxsize=None)
def impl_entries() -> tuple[_Entry, ...]:
    return tuple(_load_dict("rules_impl.txt"))


# ---------------------------------------------------------------- шаблоны в коде

_PLACEHOLDER_RES = [
    re.compile(r"(?<!\w)(?:tbd|tba|tbc|todo)(?!\w)"),
    re.compile(r"(?<!\w)уточняет\w*"),
    re.compile(r"(?<!\w)будет\s+(?:определ|уточн|согласов)\w*"),
    re.compile(r"(?<!\w)(?:подлежит\s+уточнению|требует\s+уточнения)"),
    re.compile(r"\?{2,}"),
    re.compile(r"(?<!\w)x{3,}(?!\w)"),
]
_AND_OR_RE = re.compile(r"(?<!\w)(?:и\s*/\s*или|and\s*/\s*or)(?!\w)")
_MODAL_RE = re.compile(r"(?<!\w)(?:долж(?:ен|на|но|ны)|обязан\w*|shall|must)(?!\w)")

# измеримое значение: число + единица измерения
_MEASURE_RE = re.compile(
    r"\d[\d\s]*(?:[.,]\d+)?\s*(?:%|процент\w*|мс(?!\w)|миллисекунд\w*|секунд\w*|сек(?!\w)|с(?!\w)|"
    r"минут\w*|мин(?!\w)|час\w*|ч(?!\w)|сут\w*|дн(?:я|ей|и|ь)(?!\w)|недел\w*|месяц\w*|лет(?!\w)|год\w*|"
    r"раз\w*|запрос\w*|rps|tps|[кмгт]б(?!\w)|[kmgt]b(?!\w)|пользовател\w*|транзакц\w*|операц\w*|"
    r"тенге|руб\w*|₸|цифр\w*|символ\w*|попыт\w*|ms(?!\w)|sec\w*|min\w*|hours?(?!\w)|users?(?!\w)|"
    r"requests?(?!\w))"
)
_DIGIT_RE = re.compile(r"\d")

# показатели производительности/надёжности
_PERF_RE = re.compile(
    r"(?<!\w)(?:врем(?:я|ени)|отклик\w*|задержк\w*|доступн(?:ость|ости|ой|ым|а)|нагрузк\w*|24\s*/\s*7|"
    r"24x7|круглосуточн\w*|производительн\w*|пропускн\w*|масштабир\w*|отказоустойчив\w*|надежн\w*|"
    r"availability|latency|response time|throughput|uptime)"
)
_NFR_ID_RE = re.compile(r"^(?:nfr|nf|нфт|qr|perf)[-_]", re.IGNORECASE)
_NFR_SECTION_RE = re.compile(r"нефункц|производительн|надежн|доступн|non-?functional|performance|reliab")

# инфинитивы для «перечня функций»
_INFINITIVE_RE = re.compile(r"(?<!\w)(\w{2,}(?:ть|ться|тись|ести|йти|зти))(?!\w)")
_NOT_INFINITIVE_END = ("ость", "асть", "есть", "ости", "асти")
_NOT_INFINITIVE = {
    "сеть", "путь", "часть", "память", "мать", "дочь", "печать", "тетрадь", "смерть", "треть", "четверть",
    "нить", "суть", "ртуть", "грудь", "опять", "пять", "шесть", "девять", "десять", "ведь", "плоть",
}
_AUX_VERBS = {
    "иметь", "позволять", "позволить", "обеспечивать", "обеспечить", "быть", "уметь", "мочь", "давать",
    "дать", "являться", "стать", "становиться", "предоставлять", "предоставить",
}

# ссылки на разделы
_SECTION_REF_RE = re.compile(
    r"(?<!\w)(?:раздел\w*|подраздел\w*|пункт\w*|п\.|глав\w*|section|sec\.|clause)\s*(?:№\s*)?"
    r"(?P<num>\d{1,2}(?:\.\d{1,3})*)"
)
_EXTERNAL_REF_CONTEXT_RE = re.compile(
    r"(?<!\w)(?:iso|iec|ieee|гост|стандарт\w*|закон\w*|стать(?:я|и|е|ей|ю)|постановлен\w*|приказ\w*|rfc|"
    r"указ(?:а|ом|у)?)(?!\w)"
)

_CLAUSE_DELIM_RE = re.compile(r"[,;:()!?]|\.(?=\s|$)")
_QUOTE_CONTEXT_WORDS = 8


# ---------------------------------------------------------------- вспомогательное


@dataclass
class _Ctx:
    """Требование и его текст в документе (без ID-префикса)."""

    req: Requirement
    src: str  # исходный текст требования (фрагмент Document.text или req.text)
    low: str  # fold(src)
    base: Optional[int]  # позиция src в Document.text (None — нет привязки)
    body: int  # начало текста требования в src (после ID)

    @property
    def location(self) -> str:
        return requirement_location(self.req)


def requirement_location(req: Requirement) -> str:
    parts = [req.doc_id if req.doc_id != NO_DOC_ID else req.report_id]
    if req.section:
        parts.append(f"раздел «{req.section}»")
    if req.page:
        parts.append(f"стр. {req.page}")
    return ", ".join(parts)


def _make_ctx(doc: Document, req: Requirement) -> _Ctx:
    if req.start is not None and req.end is not None:
        src, base = doc.text[req.start : req.end], req.start
    else:
        src, base = req.text, None
    body = 0
    if req.doc_id != NO_DOC_ID:
        m = re.match(
            r"^\s*\|?\s*(?:[-*•▪◦–]\s*)?(?:\*\*|__)?\[?" + re.escape(req.doc_id)
            + r"\]?(?:\*\*|__)?[.:)]?(?:\*\*|__)?\s*(?:[-–—:|]\s*)?",
            src,
        )
        if m:
            body = m.end()
    return _Ctx(req, src, fold(src), base, body)


def _clean_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("**", "").replace("__", "")).strip(" ,;:")


def _clause_span(src: str, s: int, e: int, lo: int, hi: int, words: int = _QUOTE_CONTEXT_WORDS) -> tuple[int, int]:
    """Расширяет [s, e) до границ фразы (запятая, точка в конце предложения и т.п.),
    но не более чем на `words` слов в каждую сторону."""
    left, right = lo, hi
    for m in _CLAUSE_DELIM_RE.finditer(src, lo, hi):
        if m.end() <= s:
            left = m.end()
        elif m.start() >= e:
            right = m.start()
            break
    left_tokens = [m.start() for m in re.finditer(r"\S+", src[left:s])]
    if len(left_tokens) > words:
        left += left_tokens[-words]
    right_tokens = [m.end() for m in re.finditer(r"\S+", src[e:right])]
    if len(right_tokens) > words:
        right = e + right_tokens[words - 1]
    return left, right


def _quote(ctx: _Ctx, s: int, e: int, expand: bool = True) -> str:
    if expand:
        s, e = _clause_span(ctx.src, s, e, ctx.body, len(ctx.src))
    return _clean_quote(ctx.src[s:e])


def _body_text(ctx: _Ctx) -> str:
    return ctx.low[ctx.body :]


def _violation(ctx: _Ctx, criterion: str, ref: str, severity: str, quote: str, explanation: str, fix: str) -> Violation:
    return Violation(
        requirement_id=ctx.req.report_id,
        criterion=criterion,
        standard_ref=ref,
        severity=severity,  # type: ignore[arg-type]
        quote=quote,
        location=ctx.location,
        explanation=explanation,
        fix_suggestion=fix,
        source="rule",
    )


def _dedupe_overlaps(hits: list[tuple[int, int, _Entry]]) -> list[tuple[int, int, _Entry]]:
    """Из пересекающихся совпадений оставляет самое длинное (Apache Kafka ⊃ Kafka)."""
    hits = sorted(hits, key=lambda h: (h[0], -(h[1] - h[0])))
    out: list[tuple[int, int, _Entry]] = []
    for h in hits:
        if out and h[0] < out[-1][1]:
            if h[1] - h[0] > out[-1][1] - out[-1][0]:
                out[-1] = h
            continue
        out.append(h)
    return out


def _find(entries: Iterable[_Entry], ctx: _Ctx) -> list[tuple[int, int, _Entry]]:
    hits = []
    for entry in entries:
        for m in entry.regex.finditer(ctx.low, ctx.body):
            hits.append((m.start(), m.end(), entry))
    return _dedupe_overlaps(hits)


# ---------------------------------------------------------------- проверки отдельного требования


def _check_vague(ctx: _Ctx) -> list[Violation]:
    out: list[Violation] = []
    body = _body_text(ctx)
    measurable = bool(_MEASURE_RE.search(body))
    qualitative: list[str] = []
    grouped: dict[tuple[str, str], list[str]] = {}

    for s, e, entry in _find(vague_entries(), ctx):
        word = _clean_quote(ctx.src[s:e])
        if entry.kind == "nonum":
            window = ctx.low[max(ctx.body, s - 40) : e + 80]
            if _DIGIT_RE.search(window):
                continue
            out.append(_violation(
                ctx, C_UNVERIFIABLE, REF_VERIFIABLE, "critical", _quote(ctx, s, e),
                f"«{word}» без числового значения: непонятно, с каким показателем сравнивать результат при тестировании.",
                f"Укажите целевое числовое значение и метод измерения вместо «{word}».",
            ))
        elif entry.kind == "open":
            out.append(_violation(
                ctx, C_AMBIGUOUS, REF_UNAMBIGUOUS, "major", _quote(ctx, s, e),
                f"Открытый перечень «{word}»: неизвестно, какие ещё варианты обязательны, — требование нельзя проверить полностью.",
                f"Замените «{word}» исчерпывающим перечнем вариантов.",
            ))
        else:  # vague / weak — слова из одной фразы объединяются в одно нарушение
            qualitative.append(word)
            grouped.setdefault((entry.kind, _quote(ctx, s, e)), []).append(word)

    for (kind, quote), words in grouped.items():
        listed = ", ".join(f"«{w}»" for w in dict.fromkeys(words))
        if kind == "weak":
            out.append(_violation(
                ctx, C_AMBIGUOUS, REF_UNAMBIGUOUS, "major", quote,
                f"Оборот {listed} делает требование необязательным или условным без критерия, когда оно должно выполняться.",
                f"Уберите {listed}: требование должно быть обязательным; если есть условия — перечислите их явно.",
            ))
        else:
            many = len(set(words)) > 1
            out.append(_violation(
                ctx, C_AMBIGUOUS, REF_UNAMBIGUOUS, "major", quote,
                f"{'Слова' if many else 'Слово'} {listed} — субъективная оценка без измеримого критерия; "
                "разные читатели поймут требование по-разному.",
                f"Замените {listed} измеримым критерием: значение с единицами измерения и условиями "
                "(например, «не более 2 с для 95% запросов»).",
            ))

    if qualitative and not measurable:
        out.append(_violation(
            ctx, C_UNVERIFIABLE, REF_VERIFIABLE, "critical", _clean_quote(ctx.src[ctx.body :]),
            "Требование содержит только качественные оценки ("
            + ", ".join(f"«{w}»" for w in dict.fromkeys(qualitative))
            + ") и ни одного измеримого значения с единицами — по нему нельзя построить тест с критерием прохождения.",
            "Добавьте количественный критерий приёмки: значение, единицы измерения, условия измерения.",
        ))
    return out


def _check_nfr_measure(ctx: _Ctx) -> list[Violation]:
    body = _body_text(ctx)
    m = _PERF_RE.search(body)
    if not m or _MEASURE_RE.search(body):
        return []
    is_nfr = bool(_NFR_ID_RE.match(ctx.req.doc_id)) or bool(
        ctx.req.section and _NFR_SECTION_RE.search(fold(ctx.req.section))
    )
    if not is_nfr:
        return []
    s, e = m.start() + ctx.body, m.end() + ctx.body
    word = _clean_quote(ctx.src[m.start() + ctx.body : m.end() + ctx.body])
    return [_violation(
        ctx, C_UNVERIFIABLE, REF_VERIFIABLE, "critical", _quote(ctx, s, e),
        f"Нефункциональное требование («{word}») не содержит числовых значений с единицами измерения — его нельзя проверить.",
        "Задайте целевые значения с единицами: время отклика (мс/с) и перцентиль, нагрузку (запросов/с), "
        "доступность (% за период), RTO/RPO.",
    )]


def _check_singular(ctx: _Ctx) -> list[Violation]:
    out: list[Violation] = []
    body_low = ctx.low

    for m in _AND_OR_RE.finditer(body_low, ctx.body):
        # «и/или» — прежде всего неоднозначность: неясно, обязательны оба варианта или достаточно одного
        out.append(_violation(
            ctx, C_AMBIGUOUS, REF_UNAMBIGUOUS, "major", _quote(ctx, m.start(), m.end()),
            "Конструкция «и/или» допускает разные толкования: неясно, должны выполняться оба условия или достаточно одного.",
            "Уточните, нужны оба условия («и») или любое («или»), либо разделите на отдельные требования.",
        ))

    modals = list(_MODAL_RE.finditer(body_low, ctx.body))
    if len(modals) >= 2:
        s = modals[0].start()
        e = modals[-1].end()
        out.append(_violation(
            ctx, C_SINGULAR, REF_SINGULAR, "major", _quote(ctx, s, e),
            f"В одном требовании {len(modals)} обязательства («должен/должна…»): их нельзя независимо проверить и трассировать.",
            "Разделите на отдельные требования — по одной обязанности в каждом, со своими ID.",
        ))
        return out

    verbs: list[tuple[int, int, str]] = []
    for m in _INFINITIVE_RE.finditer(body_low, ctx.body):
        w = m.group(1)
        if w in _NOT_INFINITIVE or w in _AUX_VERBS or w.endswith(_NOT_INFINITIVE_END) or w.endswith("дцать"):
            continue
        verbs.append((m.start(), m.end(), w))
    if len(verbs) >= 3:
        between = body_low[verbs[0][0] : verbs[-1][0]]
        separators = between.count(",") + len(re.findall(r"(?<!\w)(?:и|или)(?!\w)", between))
        if separators >= len(verbs) - 1:
            s = verbs[0][0]
            _, e = _clause_span(ctx.src, verbs[-1][0], verbs[-1][1], ctx.body, len(ctx.src))
            names = [_clean_quote(ctx.src[a:b]) for a, b, _ in verbs]
            out.append(_violation(
                ctx, C_SINGULAR, REF_SINGULAR, "major", _clean_quote(ctx.src[s:e]),
                f"Составное требование: в одном пункте перечислены {len(verbs)} независимые функции "
                f"({', '.join(names)}) — их нельзя независимо проверить, приоритизировать и трассировать.",
                "Разделите на отдельные требования — по одному на каждую функцию, каждому присвойте свой ID.",
            ))
    return out


def _check_placeholders(ctx: _Ctx) -> list[Violation]:
    out: list[Violation] = []
    for rx in _PLACEHOLDER_RES:
        for m in rx.finditer(ctx.low, ctx.body):
            word = _clean_quote(ctx.src[m.start() : m.end()])
            out.append(_violation(
                ctx, C_INCOMPLETE, REF_COMPLETE, "critical", _quote(ctx, m.start(), m.end()),
                f"Значение не определено («{word}»): требование неполное — его нельзя реализовать и проверить.",
                "Определите конкретное значение или зафиксируйте срок и ответственного за уточнение до начала разработки.",
            ))
    return out


def _check_impl(ctx: _Ctx) -> list[Violation]:
    out: list[Violation] = []
    for s, e, entry in _find(impl_entries(), ctx):
        word = _clean_quote(ctx.src[s:e])
        out.append(_violation(
            ctx, C_DESIGN, REF_APPROPRIATE, entry.severity, _quote(ctx, s, e),
            f"Требование предписывает решение реализации ({entry.kind}: «{word}») вместо требуемого свойства системы.",
            "Сформулируйте, какое свойство нужно обеспечить (надёжность доставки, сохранность данных, заметность "
            "элемента и т.п.); выбор технологии оставьте для архитектуры. Если это обязательное ограничение "
            "заказчика — перенесите его в раздел ограничений с обоснованием.",
        ))
    return out


def _verified(doc: Document, ctx: _Ctx, violations: list[Violation]) -> list[Violation]:
    """Оставляет только находки, цитата которых действительно найдена в тексте требования."""
    if ctx.base is None:
        return violations
    lo, hi = ctx.base, ctx.base + len(ctx.src)
    return [v for v in violations if locate(v.quote, doc.text, lo, hi) is not None]


def _unique(violations: list[Violation]) -> list[Violation]:
    seen: set[tuple] = set()
    out: list[Violation] = []
    for v in violations:
        key = (v.requirement_id, v.criterion, v.quote)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def check_requirement(doc: Document, req: Requirement) -> list[Violation]:
    ctx = _make_ctx(doc, req)
    found = (
        _check_vague(ctx)
        + _check_nfr_measure(ctx)
        + _check_singular(ctx)
        + _check_placeholders(ctx)
        + _check_impl(ctx)
    )
    # NFR-проверка точнее общей «только качественные оценки» — если сработали обе, оставляем NFR
    nfr = [v for v in found if v.criterion == C_UNVERIFIABLE and v.explanation.startswith("Нефункциональное")]
    if nfr:
        found = [v for v in found if not (v.criterion == C_UNVERIFIABLE and v.explanation.startswith("Требование содержит"))]
    return _unique(_verified(doc, ctx, found))


def check(doc: Document, requirements: list[Requirement]) -> list[Violation]:
    """Детерминированные проверки отдельных требований (source='rule')."""
    out: list[Violation] = []
    for req in requirements:
        out.extend(check_requirement(doc, req))
    return out


# ---------------------------------------------------------------- проверки уровня набора


def _requirement_at(seg: SegmentationResult, offset: int) -> Optional[Requirement]:
    for r in seg.requirements:
        if r.start is not None and r.end is not None and r.start <= offset < r.end:
            return r
    return None


def _section_at(seg: SegmentationResult, offset: int) -> Optional[str]:
    starts = [s.start for s in seg.sections]
    i = bisect.bisect_right(starts, offset) - 1
    return seg.sections[i].label if i >= 0 else None


def _place(doc: Document, seg: SegmentationResult, offset: int) -> str:
    parts = []
    section = _section_at(seg, offset)
    if section:
        parts.append(f"раздел «{section}»")
    page = doc.page_at(offset)
    if page:
        parts.append(f"стр. {page}")
    return ", ".join(parts) or "Документ целиком"


def _line_bounds(text: str, offset: int) -> tuple[int, int]:
    a = text.rfind("\n", 0, offset) + 1
    b = text.find("\n", offset)
    return a, (len(text) if b < 0 else b)


def check_section_refs(doc: Document, seg: SegmentationResult) -> list[Violation]:
    """Ссылки на разделы, которых нет в документе (уровень набора: Complete / Traceable)."""
    numbers = {s.number.rstrip(".") for s in seg.sections if s.number}
    if not numbers:
        return []  # разделы не нумерованы — проверить ссылки нельзя
    low = fold(doc.text)
    existing = ", ".join(sorted((n for n in numbers if "." not in n), key=lambda x: int(x)))
    out: list[Violation] = []
    for m in _SECTION_REF_RE.finditer(low):
        num = m.group("num").rstrip(".")
        if num in numbers or any(n.startswith(num + ".") for n in numbers):
            continue
        if _EXTERNAL_REF_CONTEXT_RE.search(low[max(0, m.start() - 60) : m.start()]):
            continue  # ссылка на пункт внешнего стандарта/закона
        req = _requirement_at(seg, m.start())
        if req is not None:
            ctx = _make_ctx(doc, req)
            rel_s, rel_e = m.start() - (ctx.base or 0), m.end() - (ctx.base or 0)
            quote = _quote(ctx, rel_s, rel_e) if ctx.base is not None else _clean_quote(doc.text[m.start() : m.end()])
            location, req_id = requirement_location(req), req.report_id
        else:
            a, b = _line_bounds(doc.text, m.start())
            quote = _clean_quote(re.sub(r"^\s*[-*•]\s+", "", doc.text[a:b]))
            location, req_id = _place(doc, seg, m.start()), None
        out.append(Violation(
            requirement_id=req_id,
            criterion=C_INCOMPLETE,
            standard_ref=REF_SET_TRACEABLE,
            severity="critical",
            quote=quote,
            location=location,
            explanation=f"Ссылка на раздел {num}, которого нет в документе (разделы верхнего уровня: {existing}). "
            "Нужные сведения отсутствуют, трассировка нарушена.",
            fix_suggestion=f"Исправьте ссылку на существующий раздел или добавьте раздел {num} с недостающими сведениями.",
            source="rule",
        ))
    return out


def check_document_placeholders(doc: Document, seg: SegmentationResult) -> list[Violation]:
    """TBD/«уточняется» вне требований (допущения, ограничения, описания) — неполнота набора."""
    spans = [(r.start, r.end) for r in seg.requirements if r.start is not None and r.end is not None]
    low = fold(doc.text)
    out: list[Violation] = []
    seen_lines: set[int] = set()
    for rx in _PLACEHOLDER_RES:
        for m in rx.finditer(low):
            if any(a <= m.start() < b for a, b in spans):
                continue  # внутри требования — это находка check()
            a, b = _line_bounds(doc.text, m.start())
            if a in seen_lines:
                continue
            seen_lines.add(a)
            word = _clean_quote(doc.text[m.start() : m.end()])
            quote = _clean_quote(re.sub(r"^\s*(?:[-*•]\s+|#+\s+)", "", doc.text[a:b]))
            out.append(Violation(
                requirement_id=None,
                criterion=C_INCOMPLETE,
                standard_ref=REF_SET_COMPLETE,
                severity="critical",
                quote=quote,
                location=_place(doc, seg, m.start()),
                explanation=f"В документе остался незаполненный параметр («{word}»); требования, которые на него "
                "опираются, нельзя реализовать и проверить.",
                fix_suggestion="Определите значение или зафиксируйте срок и ответственного за уточнение до начала разработки.",
                source="rule",
            ))
    return out


def check_set(doc: Document, seg: SegmentationResult) -> list[Violation]:
    """Детерминированные проверки уровня набора (используются в checks_set)."""
    return check_section_refs(doc, seg) + check_document_placeholders(doc, seg)
