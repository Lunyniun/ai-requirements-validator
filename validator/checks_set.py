"""Проверка набора требований целиком: ISO/IEC/IEEE 29148:2018 п.5.2.6 (Complete, Consistent,
Feasible, Comprehensible, Able to be validated), IEEE 830-1998 п.4.3 (Consistent, Complete,
Ranked, Modifiable, Traceable).

1. Детерминированно: битые ссылки и TBD вне требований (rules.check_set), нет приоритетов (Ranked),
   дубли ID / нет ID / пропуски в нумерации (Traceable), почти одинаковые тексты (rapidfuzz).
2. Противоречия: пары из шага 6 + LLM-проход по группам требований одной темы. Одна запись на пару
   с обеими цитатами; нарушения шага 6 получают see_also="S-xx" (не считаются дважды).
3. Дубликаты/пересечения: тот же LLM-проход + сходство текста.
4. Терминология: LLM строит карту «понятие → варианты названий с местами», сверка с глоссарием.
   Одна запись на понятие; нарушения шага 6 по терминологии получают see_also.
5. Полнота: чек-лист data/completeness_checklist.yaml, по каждому аспекту covered/partial/missing;
   без конкретных missing_items находка отбрасывается; «частично» на дефектных требованиях → see_also.
6. Нумерация нарушений набора: S-01, S-02…
"""

from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

import yaml
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from . import rules
from .checks_single import (
    _clean,
    _exact_quote,
    _locate_in_req,
    _rid,
    _stem_sets,
    _strip_quote,
    build_context,
    glossary_text,
)
from .criteria import SET_STANDARD_REF, SEVERITY, STANDARD_REF
from .llm.base import LLMClient
from .models import NO_DOC_ID, Document, Occurrence, Requirement, Section, SegmentationResult, Violation
from .quote_verify import locate
from .rules import fold, requirement_location
from .segmenter import ID_CORE

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"
DATA_DIR = Path(__file__).parent / "data"

GROUP_MAX = 12
DUPLICATE_TEXT_RATIO = 92  # почти одинаковые тексты — дубликат без LLM
CANDIDATE_TEXT_RATIO = 70  # похожие тексты — в одну группу для LLM
DOC_TEXT_MAX_CHARS = 24000
TERMS_CHUNK = 60

_PRIORITY_RE = re.compile(
    r"приоритет|важност|критичност|must have|should have|could have|moscow|priority|(?<!\w)p[0-3](?!\w)|"
    r"стабильност|обязательн(?:ое|ый|ая)\s*/\s*желательн"
)
_ID_NUM_RE = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)$")


# ---------------------------------------------------------------- результат


@dataclass
class SetCheckStats:
    llm_calls: int = 0
    quote_retries: int = 0
    dropped_quotes: int = 0
    log: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def note(self, msg: str) -> None:
        with self._lock:
            self.log.append(msg)
        log.warning(msg)

    def add(self, **counts: int) -> None:
        """Потокобезопасное увеличение счётчиков (группы проверяются параллельно)."""
        with self._lock:
            for k, n in counts.items():
                setattr(self, k, getattr(self, k) + n)


@dataclass
class SetCheckResult:
    violations: list[Violation]  # нарушения набора с id S-xx
    single_violations: list[Violation]  # нарушения шага 6 с проставленными see_also
    stats: SetCheckStats
    aspects: dict[str, str] = field(default_factory=dict)  # id аспекта -> covered/partial/missing
    aspect_results: list["AspectResult"] = field(default_factory=list)


# ---------------------------------------------------------------- общие помощники


def _req_index(seg: SegmentationResult) -> dict[str, Requirement]:
    return {r.report_id: r for r in seg.requirements}


def _verify(doc: Document, req: Requirement, quote: str) -> Optional[str]:
    q = _strip_quote(quote or "")
    span = _locate_in_req(doc, req, q) if q else None
    return _exact_quote(doc, req, span) if span else None


def _verify_doc(doc: Document, quote: str) -> Optional[tuple[str, int]]:
    q = _strip_quote(quote or "")
    span = locate(q, doc.text) if q else None
    if not span:
        return None
    return _clean(doc.text[span[0] : span[1]]).strip(" ,;:"), span[0]


def _first_words(text: str, n: int = 12) -> str:
    words = _clean(text).split()
    return " ".join(words[:n])


def _req_quote(doc: Document, req: Requirement, n: int = 12) -> str:
    """Начало требования дословно (для ссылок без конкретной фразы)."""
    q = _first_words(req.text, n)
    return _verify(doc, req, q) or q


def _place(doc: Document, seg: SegmentationResult, offset: int) -> tuple[str, Optional[str]]:
    """(location, requirement_id) для позиции в тексте."""
    for r in seg.requirements:
        if r.start is not None and r.end is not None and r.start <= offset < r.end:
            return requirement_location(r), r.report_id
    sec = None
    for s in seg.sections:
        if s.start <= offset:
            sec = s
    parts = [f"раздел «{sec.label}»"] if sec else []
    page = doc.page_at(offset)
    if page:
        parts.append(f"стр. {page}")
    return (", ".join(parts) or "Документ целиком"), None


def _section_location(s: Section) -> str:
    return f"раздел «{s.label}»" + (f", стр. {s.page}" if s.page else "")


def _top_section_of(seg: SegmentationResult, offset: int) -> Optional[Section]:
    top = None
    for s in seg.sections:
        if s.start <= offset and s.level == 1 and s.number:
            top = s
    return top


def _requirements_anchor(seg: SegmentationResult) -> Optional[Section]:
    """Раздел верхнего уровня, где начинаются требования (для дефектов «нет X у требований»)."""
    first = next((r for r in seg.requirements if r.start is not None), None)
    return _top_section_of(seg, first.start) if first else None


def _set_violation(criterion: str, quote: str, location: str, explanation: str, fix: str, *,
                   severity: Optional[str] = None, source: str = "llm", ref: Optional[str] = None,
                   related: Optional[list[str]] = None, occurrences: Optional[list[Occurrence]] = None,
                   aspect: Optional[str] = None) -> Violation:
    return Violation(
        requirement_id=None,
        criterion=criterion,  # type: ignore[arg-type]
        standard_ref=ref or SET_STANDARD_REF.get(criterion) or STANDARD_REF[criterion],
        severity=(severity or SEVERITY[criterion]),  # type: ignore[arg-type]
        quote=quote,
        location=location,
        explanation=explanation,
        fix_suggestion=fix,
        source=source,  # type: ignore[arg-type]
        related_requirement_ids=related or [],
        occurrences=occurrences or [],
        aspect=aspect,
    )


def _ask(llm: LLMClient, stats: SetCheckStats, system: str, user: str, schema: type[BaseModel],
         process: Callable[[dict[str, Any]], tuple[list[Any], list[str]]],
         key: Callable[[Any], Any], validate=None, what: str = "") -> list[Any]:
    """Вызов LLM + проверка цитат: при ненайденных — один повтор с перечнем ошибок,
    результат = объединение проверенных находок обоих ответов; остальное отбрасывается."""
    stats.add(llm_calls=1)
    items, bad = process(llm.generate_json(system, user, schema, validate=validate))
    if not bad:
        return items
    stats.add(quote_retries=1)
    stats.note(f"{what}: цитаты не найдены в документе ({len(bad)} шт.) — повтор")
    feedback = (
        "\n\nВНИМАНИЕ. В предыдущей попытке эти цитаты НЕ найдены в тексте (указанных требований):\n"
        + "\n".join(f"- «{q}»" for q in bad)
        + "\nКопируй цитаты символ в символ из текста. Верни полный ответ заново."
    )
    stats.add(llm_calls=1)
    items2, bad2 = process(llm.generate_json(system, user + feedback, schema, validate=validate))
    seen = {key(i) for i in items}
    items += [i for i in items2 if key(i) not in seen]
    for q in bad2:
        stats.add(dropped_quotes=1)
        stats.note(f"{what}: цитата не найдена после повтора, отброшена: «{q}»")
    return items


# ---------------------------------------------------------------- 1. детерминированные проверки


def check_ranking(doc: Document, seg: SegmentationResult) -> list[Violation]:
    """IEEE 830 п.4.3.5: нет ни приоритета у требований (колонка/атрибут таблицы), ни схемы ранжирования в тексте."""
    if not seg.requirements or _PRIORITY_RE.search(fold(doc.text)):
        return []
    if any(_PRIORITY_RE.search(fold(k)) for r in seg.requirements for k in r.attributes):
        return []
    anchor = _requirements_anchor(seg)
    return [_set_violation(
        "отсутствие ранжирования",
        anchor.heading if anchor else "",
        _section_location(anchor) if anchor else "Документ целиком",
        f"Ни у одного из {len(seg.requirements)} требований не указаны приоритет (важность) и стабильность — "
        "нельзя спланировать очерёдность реализации и объём тестирования, оценить влияние изменений.",
        "Добавьте каждому требованию атрибуты «приоритет» (например, MoSCoW: Must/Should/Could) и «стабильность».",
        source="rule",
    )]


def check_traceability(doc: Document, seg: SegmentationResult) -> list[Violation]:
    reqs = seg.requirements
    if not reqs:
        return []
    out: list[Violation] = []
    with_ids = [r for r in reqs if r.doc_id != NO_DOC_ID]

    if not with_ids:
        anchor = _requirements_anchor(seg)
        first = reqs[0]
        out.append(_set_violation(
            "нетрассируемость", _req_quote(doc, first, 8), requirement_location(first),
            f"Ни одно из {len(reqs)} требований не имеет уникального идентификатора (в отчёте им присвоены "
            "R-001…) — на требования нельзя сослаться из тестов, задач и изменений."
            + (f" Требования начинаются в разделе «{anchor.label}»." if anchor else ""),
            "Присвойте каждому требованию уникальный устойчивый ID (например, FR-01, NFR-01).",
            source="rule",
        ))
        return out

    seen: dict[str, Requirement] = {}
    for r in with_ids:
        if r.doc_id in seen:
            out.append(_set_violation(
                "нетрассируемость", _req_quote(doc, r, 8), requirement_location(r),
                f"Идентификатор {r.doc_id} используется повторно (первое вхождение — "
                f"{requirement_location(seen[r.doc_id])}): ссылки на требование неоднозначны.",
                f"Присвойте повторному требованию новый уникальный ID вместо {r.doc_id}.",
                source="rule", related=[seen[r.doc_id].report_id, r.report_id],
            ))
        else:
            seen[r.doc_id] = r

    groups: dict[str, list[tuple[int, Requirement]]] = {}
    for r in with_ids:
        m = _ID_NUM_RE.match(r.doc_id)
        if m:
            groups.setdefault(m.group("prefix"), []).append((int(m.group("num")), r))
    for prefix, items in groups.items():
        nums = {n for n, _ in items}
        if len(nums) < 3:
            continue
        missing = sorted(set(range(min(nums), max(nums) + 1)) - nums)
        if not missing:
            continue
        after = min((x for x in items if x[0] > missing[0]), key=lambda x: x[0])[1]
        shown = ", ".join(f"{prefix}{str(n).zfill(len(after.doc_id) - len(prefix))}" for n in missing[:10])
        out.append(_set_violation(
            "нетрассируемость", _req_quote(doc, after, 8), requirement_location(after),
            f"Пропуски в нумерации {prefix}…: нет {shown}{' и др.' if len(missing) > 10 else ''}. "
            "Неясно, удалены ли требования намеренно или потеряны.",
            "Восстановите пропущенные требования или явно отметьте их как исключённые (с причиной).",
            source="rule", severity="minor",
        ))
    return out


def deterministic(doc: Document, seg: SegmentationResult) -> list[Violation]:
    return rules.check_set(doc, seg) + check_ranking(doc, seg) + check_traceability(doc, seg)


# ---------------------------------------------------------------- 2–3. противоречия и дубликаты


class _Pair(BaseModel):
    req_a: str
    quote_a: str
    req_b: str
    quote_b: str
    explanation: str
    fix_suggestion: str = ""


class _GroupResponse(BaseModel):
    contradictions: list[_Pair] = Field(default_factory=list)
    duplicates: list[_Pair] = Field(default_factory=list)


@dataclass
class PairFinding:
    kind: str  # противоречие | дублирование
    a: str
    b: str
    quote_a: str
    quote_b: str
    explanation: str
    fix: str
    source: str = "llm"
    more: list["PairFinding"] = field(default_factory=list)  # пары той же проблемы, объединённые с этой

    @property
    def key(self) -> tuple[str, frozenset]:
        return self.kind, frozenset((self.a, self.b))


def _text_similarity_pairs(seg: SegmentationResult, threshold: float) -> list[tuple[str, str, float]]:
    reqs = seg.requirements
    norm = [fold(r.text) for r in reqs]
    out = []
    for i in range(len(reqs)):
        for j in range(i + 1, len(reqs)):
            score = fuzz.token_set_ratio(norm[i], norm[j])
            if score >= threshold:
                out.append((reqs[i].report_id, reqs[j].report_id, score))
    return out


def topic_groups(seg: SegmentationResult, extra_edges: list[tuple[str, str]] = ()) -> list[list[Requirement]]:
    """Группы требований одной темы: компоненты графа «общие значимые слова» + похожие тексты
    + пары-кандидаты из шага 6. Большие компоненты режутся по GROUP_MAX."""
    reqs = seg.requirements
    stems = _stem_sets(reqs, prefix=4 if seg.method == "mixed" else 5)
    parent = {r.report_id: r.report_id for r in reqs}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        if a in parent and b in parent:
            parent[find(a)] = find(b)

    for i, ra in enumerate(reqs):
        a = stems[ra.report_id]
        for rb in reqs[i + 1 :]:
            b = stems[rb.report_id]
            common = len(a & b)
            if common >= 2 and a and b and common / min(len(a), len(b)) >= 0.3:
                union(ra.report_id, rb.report_id)
    for a, b, _ in _text_similarity_pairs(seg, CANDIDATE_TEXT_RATIO):
        union(a, b)
    for a, b in extra_edges:
        union(a, b)

    comps: dict[str, list[Requirement]] = {}
    for r in reqs:
        comps.setdefault(find(r.report_id), []).append(r)
    groups = []
    for comp in comps.values():
        if len(comp) < 2:
            continue
        for i in range(0, len(comp), GROUP_MAX):
            chunk = comp[i : i + GROUP_MAX]
            if len(chunk) >= 2:
                groups.append(chunk)
    seen = {frozenset(r.report_id for r in g) for g in groups}

    def add(group: list[Requirement]) -> None:
        key = frozenset(r.report_id for r in group)
        if len(group) >= 2 and key not in seen:
            seen.add(key)
            groups.append(group)

    # все пары внутри небольшого раздела — одним вызовом (Ф-3 «один push за месяц» ↔ Ф-4 «push независимо
    # от истории»: общих слов мало, но это соседние правила одного раздела)
    by_section: dict[str, list[Requirement]] = {}
    for r in reqs:
        by_section.setdefault(r.section or "", []).append(r)
    for sec_reqs in by_section.values():
        if len(sec_reqs) <= GROUP_MAX:
            add(sec_reqs)
    # критерии приёмки сверяются с функциональными требованиями (ожидаемый результат должен из них следовать)
    acc = [r for r in reqs if _ACCEPTANCE_RE.search(fold(r.section or ""))]
    func = [r for r in reqs if _FUNCTIONAL_RE.search(fold(r.section or ""))
            and not _NONFUNCTIONAL_RE.search(fold(r.section or "")) and r not in acc]
    if acc and func and len(acc) < GROUP_MAX:
        size = GROUP_MAX - len(acc)
        for i in range(0, len(func), size):
            add(sorted(acc + func[i : i + size], key=lambda r: r.start))

    if seg.method == "mixed":
        # разделы без ID (спецификация API, таблицы параметров, коды ответов) редко делят слова с соседями:
        # «REST type | GET» и «Сохранение порога», «200 или 201» и «200. Created». Добавляем окна подряд
        # идущих требований с перекрытием — соседние утверждения одного раздела и стык частей A/B сверяются.
        order = sorted(reqs, key=lambda r: r.start)
        step = max(2, GROUP_MAX * 2 // 3)
        for i in range(0, max(1, len(order) - GROUP_MAX + step), step):
            win = order[i : i + GROUP_MAX]
            key = frozenset(r.report_id for r in win)
            if len(win) >= 2 and key not in seen:
                seen.add(key)
                groups.append(win)
    return groups


_ACCEPTANCE_RE = re.compile(r"приемк|acceptance")
_FUNCTIONAL_RE = re.compile(r"функциональн|functional")
_NONFUNCTIONAL_RE = re.compile(r"нефункциональн|non-?functional")

ACCEPTANCE_HINT = (
    "\n\nВ группе есть строки критериев приёмки (исходные условия | действие | ожидаемый результат). Сверь "
    "каждую с функциональными требованиями группы: если ожидаемый результат не следует из требований или "
    "противоречит им (другой месяц/период, другая сумма, push там, где его быть не должно), — это противоречие "
    "между строкой критерия и требованием."
)

MIXED_PAIRS_HINT = (
    "\n\nЧасть требований — из разделов без ID, в т.ч. спецификации API (строки таблиц параметров, коды "
    "ответов, логика метода). Сверь также: тип запроса и URL с назначением метода (чтение/сохранение); коды "
    "ответов между собой (какой код успешный, 200 или 201, какой код для чужого ресурса — 403 или 404) и с "
    "примерами тел; поля, форматы и типы ответа с параметрами запроса и требованиями к данным; диапазоны и "
    "единицы (тенге/тиыны) с функциональными требованиями; критерии приёмки с функциональными требованиями."
)


def _where(r: Requirement) -> str:
    where = r.section or "—"
    if "Колонки таблицы" in r.attributes:
        where += f"; строка таблицы, колонки: {r.attributes['Колонки таблицы']}"
    return where


def _partners_from_single(single: list[Violation], ids: set[str]) -> list[tuple[Violation, list[str]]]:
    """Противоречия шага 6 и ID вторых требований, упомянутых в объяснении."""
    out = []
    for v in single:
        if v.criterion != "противоречие" or not v.requirement_id:
            continue
        mentioned = [m for m in re.findall(rf"{ID_CORE}|R-\d{{3}}", v.explanation) if m in ids]
        out.append((v, [m for m in dict.fromkeys(mentioned) if m != v.requirement_id]))
    return out


def find_pairs(doc: Document, seg: SegmentationResult, llm: Optional[LLMClient], single: list[Violation],
               stats: SetCheckStats) -> list[PairFinding]:
    idx = _req_index(seg)
    from_single = _partners_from_single(single, set(idx))
    edges = [(v.requirement_id, p) for v, ps in from_single for p in ps]
    found: dict[tuple, PairFinding] = {}

    # почти одинаковые тексты — дубликаты без LLM
    for a, b, score in _text_similarity_pairs(seg, DUPLICATE_TEXT_RATIO):
        pf = PairFinding("дублирование", a, b, _req_quote(doc, idx[a]), _req_quote(doc, idx[b]),
                         f"Тексты требований {a} и {b} совпадают на {score:.0f}%.",
                         f"Оставьте одно требование, второе удалите или замените ссылкой на {a}.", source="rule")
        found[pf.key] = pf

    if llm is not None:
        system = (PROMPTS_DIR / "set_contradictions.md").read_text(encoding="utf-8")
        context = build_context(doc, seg)
        def check_group(group: list[Requirement]) -> list[PairFinding]:
            gids = {r.report_id for r in group}

            def process(data: dict[str, Any], gids=gids) -> tuple[list[PairFinding], list[str]]:
                items, bad = [], []
                for kind, key in (("противоречие", "contradictions"), ("дублирование", "duplicates")):
                    for p in data.get(key, []):
                        a, b = _rid(p["req_a"]), _rid(p["req_b"])
                        if a == b or a not in gids or b not in gids:
                            continue
                        qa, qb = _verify(doc, idx[a], p["quote_a"]), _verify(doc, idx[b], p["quote_b"])
                        if qa is None:
                            bad.append(p["quote_a"])
                        if qb is None:
                            bad.append(p["quote_b"])
                        if qa and qb:
                            items.append(PairFinding(kind, a, b, qa, qb, _clean(p["explanation"]),
                                                     _clean(p.get("fix_suggestion") or "")))
                return items, bad

            lines = "\n".join(f"[{r.report_id}] ({_where(r)}) {r.text}" for r in group)
            user = f"{context}\n\nГруппа требований одной темы ({len(group)}):\n{lines}"
            if seg.method == "mixed":
                user += MIXED_PAIRS_HINT
            if any(_ACCEPTANCE_RE.search(fold(r.section or "")) for r in group):
                user += ACCEPTANCE_HINT
            what = f"Набор/противоречия {group[0].report_id}…{group[-1].report_id}"
            return _ask(llm, stats, system, user, _GroupResponse, process, key=lambda x: x.key, what=what)

        for group_pairs in llm.map(check_group, topic_groups(seg, edges)):  # группы — параллельно
            for pf in group_pairs:
                found.setdefault(pf.key, pf)

    # противоречия шага 6, которых нет среди найденных пар
    for v, partners in from_single:
        for p in partners:
            key = ("противоречие", frozenset((v.requirement_id, p)))
            if key in found:
                continue
            other = next((w for w, _ in from_single if w.requirement_id == p), None)
            found[key] = PairFinding(
                "противоречие", v.requirement_id, p, v.quote,
                other.quote if other else _req_quote(doc, idx[p]),
                v.explanation, v.fix_suggestion,
            )

    order = {r.report_id: i for i, r in enumerate(seg.requirements)}
    pairs = []
    for pf in _merge_pairs(list(found.values()), stats):
        if order[pf.a] > order[pf.b]:
            pf.a, pf.b, pf.quote_a, pf.quote_b = pf.b, pf.a, pf.quote_b, pf.quote_a
        pairs.append(pf)
    pairs.sort(key=lambda p: (p.kind != "противоречие", order[p.a], order[p.b]))
    return pairs


_SELF_DENIAL_RE = re.compile(
    r"(?i)это не (?:конфликт|противоречие)|не является противоречием|противоречия нет|нет противоречия"
    r"|is not a (?:conflict|contradiction)|no contradiction"
)


def _quotes_overlap(q1: str, q2: str) -> bool:
    a, b = q1.casefold(), q2.casefold()
    return a in b or b in a or fuzz.partial_ratio(a, b) >= 90


_SIG_RE = re.compile(r"`([^`]+)`|\b([A-Za-z_][A-Za-z_0-9]{2,}|\d{3})\b")
_SIG_STOP = {"the", "and", "for", "rest", "type", "api", "json", "url", "curl"}


def _signature(p: PairFinding) -> set[str]:
    """Технические идентификаторы объяснения: поля, типы, методы, коды ответа (amount, integer, GET, 404)."""
    out = set()
    for tick, word in _SIG_RE.findall(p.explanation):
        t = (tick or word).strip().lower()
        if t and t not in _SIG_STOP:
            out.add(t)
    return out


def _same_topic(p: PairFinding, o: PairFinding) -> bool:
    """Пары с общей цитатой объединяются, только если объяснения про одно и то же (или идентификаторов нет)."""
    if p is o:
        return True
    a, b = _signature(p), _signature(o)
    return not a or not b or len(a & b) / min(len(a), len(b)) >= 0.5


def _same_object(p: PairFinding, o: PairFinding) -> bool:
    """Один объект (поле/параметр) и один вид конфликта: почти одинаковый набор идентификаторов и общее поле."""
    a, b = _signature(p), _signature(o)
    if len(a) < 2 or len(b) < 2:
        return False
    return len(a & b) / len(a | b) >= 0.6


def _merge_pairs(pairs: list[PairFinding], stats: SetCheckStats) -> list[PairFinding]:
    """1) противоречие, которое модель сама же отрицает в объяснении, — отбросить;
    2) пара, найденная и как противоречие, и как дубликат, — оставить противоречие;
    3) противоречия с общим требованием и той же цитатой в нём — одна проблема («GET у метода сохранения»
       против URL, CURL и описания): одна запись со всеми требованиями и цитатами."""
    kept = [p for p in pairs if not (p.kind == "противоречие" and p.source == "llm"
                                     and _SELF_DENIAL_RE.search(p.explanation))]
    contra_keys = {frozenset((p.a, p.b)) for p in kept if p.kind == "противоречие"}
    kept = [p for p in kept if p.kind == "противоречие" or frozenset((p.a, p.b)) not in contra_keys]

    # «звёзды» без транзитивности: центр — требование + цитата в нём; к центру — все пары, у которых в этом
    # требовании та же цитата. Жадно: сначала центр с наибольшим числом пар (цепочки A–B, B–C, C–D не склеиваются).
    rest = [p for p in kept if p.kind == "противоречие"]
    merged: list[PairFinding] = []
    while rest:
        best: list[PairFinding] = [rest[0]]
        for p in rest:
            for rid, q in ((p.a, p.quote_a), (p.b, p.quote_b)):
                star = [o for o in rest if ((o.a == rid and _quotes_overlap(q, o.quote_a))
                        or (o.b == rid and _quotes_overlap(q, o.quote_b))) and _same_topic(p, o)]
                if len(star) > len(best):
                    best = star
        head = best[0]
        head.more = best[1:]
        merged.append(head)
        rest = [p for p in rest if not any(p is s for s in best)]
    # один объект и один вид конфликта (тип `amount` в запросе и в ответе) — одна запись, даже без общей цитаты
    i = 0
    while i < len(merged):
        j = i + 1
        while j < len(merged):
            if _same_object(merged[i], merged[j]):
                merged[i].more += [merged[j], *merged[j].more]
                del merged[j]
            else:
                j += 1
        i += 1
    dropped = len(pairs) - len(kept) + sum(len(p.more) for p in merged)
    if dropped:
        stats.note(f"Пары набора: объединено/отброшено повторов одной проблемы — {dropped}")
    return merged + [p for p in kept if p.kind != "противоречие"]


def pair_violation(pf: PairFinding, seg: SegmentationResult) -> Violation:
    idx = _req_index(seg)
    order = {r.report_id: i for i, r in enumerate(seg.requirements)}
    occ: dict[str, str] = {}
    for p in [pf, *pf.more]:
        for rid, q in ((p.a, p.quote_a), (p.b, p.quote_b)):
            occ.setdefault(rid, q)
    rids = sorted(occ, key=order.__getitem__)
    locs = {r: requirement_location(idx[r]) for r in rids}
    label = {r: idx[r].doc_id if idx[r].doc_id != NO_DOC_ID else r for r in rids}
    what = "Противоречие" if pf.kind == "противоречие" else "Дублирование/пересечение"
    names = " и ".join([", ".join(label[r] for r in rids[:-1]), label[rids[-1]]])
    explanation = f"{what} между {names}: {pf.explanation}"
    for p in pf.more:  # объединённые пары той же проблемы — коротко, что добавляет каждая
        explanation += f" Также {label[p.a]} ↔ {label[p.b]}: {p.explanation}"
    return _set_violation(
        pf.kind, occ[rids[0]], " ↔ ".join(locs[r] for r in rids), explanation,
        pf.fix or ("Согласуйте требования: оставьте одно значение и исправьте второе требование."
                   if pf.kind == "противоречие" else "Объедините требования или удалите повтор."),
        source=pf.source, related=rids,
        occurrences=[Occurrence(requirement_id=r, quote=occ[r], location=locs[r]) for r in rids],
    )


# ---------------------------------------------------------------- 4. терминология


class _TermOcc(BaseModel):
    req_id: str
    quote: str


class _TermVariant(BaseModel):
    term: str
    occurrences: list[_TermOcc] = Field(default_factory=list)


class _Concept(BaseModel):
    concept: str
    glossary_term: Optional[str] = None
    variants: list[_TermVariant] = Field(default_factory=list)


class _TermResponse(BaseModel):
    concepts: list[_Concept] = Field(default_factory=list)


def _stem(term: str) -> str:
    return " ".join(w[:5] for w in re.findall(r"\w+", fold(term)))


def _term_in_quote(term: str, quote: str) -> bool:
    """Есть ли в цитате слово термина с учётом склонения: общий префикс ≥ 4 букв
    («Заявка» — «Заявок», «Клиент» — «Клиенту»); короткие слова — целиком."""
    words = re.findall(r"\w+", fold(term))
    if not words:
        return False
    tw = words[0]
    for qw in re.findall(r"\w+", fold(quote)):
        n = 0
        for a, b in zip(tw, qw):
            if a != b:
                break
            n += 1
        if n >= min(4, len(tw), len(qw)) and (n >= 4 or n == len(tw) == len(qw)):
            return True
    return False


@dataclass
class ConceptFinding:
    concept: str
    glossary_term: Optional[str]
    variants: dict[str, list[tuple[str, str]]]  # term -> [(req_id, quote)]


def find_terminology(doc: Document, seg: SegmentationResult, llm: LLMClient, stats: SetCheckStats) -> list[ConceptFinding]:
    idx = _req_index(seg)
    system = (PROMPTS_DIR / "set_terminology.md").read_text(encoding="utf-8")
    label, gloss = glossary_text(doc, seg)
    gloss_block = f"Глоссарий (раздел «{label}»):\n{gloss}" if gloss else "Глоссарий в документе отсутствует."
    merged: dict[str, ConceptFinding] = {}

    def check_chunk(chunk: list[Requirement]) -> list[ConceptFinding]:

        def process(data: dict[str, Any]) -> tuple[list[ConceptFinding], list[str]]:
            items, bad = [], []
            for c in data.get("concepts", []):
                variants: dict[str, list[tuple[str, str]]] = {}
                for var in c.get("variants", []):
                    term = _clean(var["term"])
                    for occ in var.get("occurrences", []):
                        rid = _rid(occ["req_id"])
                        req = idx.get(rid)
                        q = _verify(doc, req, occ["quote"]) if req else None
                        if q is None or not _term_in_quote(term, q):
                            bad.append(occ["quote"])
                            continue
                        variants.setdefault(term, []).append((rid, q))
                if variants:
                    items.append(ConceptFinding(_clean(c["concept"]), c.get("glossary_term"), variants))
            return items, bad

        lines = "\n".join(f"[{r.report_id}] {r.text}" for r in chunk)
        user = f"{gloss_block}\n\nТребования ({len(chunk)}):\n{lines}"
        return _ask(llm, stats, system, user, _TermResponse, process, key=lambda x: fold(x.concept),
                    what="Терминология")

    chunks = [seg.requirements[i : i + TERMS_CHUNK] for i in range(0, len(seg.requirements), TERMS_CHUNK)]
    for found in llm.map(check_chunk, chunks):
        for cf in found:
            key = fold(cf.concept)
            if key in merged:
                for t, occs in cf.variants.items():
                    merged[key].variants.setdefault(t, []).extend(occs)
            else:
                merged[key] = cf
    return list(merged.values())


_GLOSSARY_TERM_RE = re.compile(r"^\s*(?:[-*•]\s*)?\**\s*([^—–:*]{2,60}?)\s*\**\s*[—–:]\s")


def glossary_terms(doc: Document, seg: SegmentationResult) -> dict[str, str]:
    """Термины глоссария: основа первого слова → термин («клиен» → «Клиент»)."""
    _, text = glossary_text(doc, seg)
    terms: dict[str, str] = {}
    for line in text.splitlines():
        m = _GLOSSARY_TERM_RE.match(line)
        if m:
            term = _clean(m.group(1))
            terms.setdefault(_stem(term).split()[0], term) if _stem(term) else None
    return terms


def terminology_violation(cf: ConceptFinding, doc: Document, seg: SegmentationResult) -> Optional[Violation]:
    idx = _req_index(seg)
    if not cf.glossary_term:
        # LLM не указала термин глоссария — проверяем сами: если вариант есть в глоссарии, он и есть термин
        gterms = glossary_terms(doc, seg)
        for t in cf.variants:
            first = _stem(t).split()[0] if _stem(t) else ""
            if first in gterms:
                cf.glossary_term = gterms[first]
                break
    gl_stem = _stem(cf.glossary_term) if cf.glossary_term else None
    by_stem: dict[str, str] = {}
    for t in cf.variants:
        by_stem.setdefault(_stem(t), t)
    if gl_stem:
        wrong = [t for t in cf.variants if _stem(t) != gl_stem]
        if not wrong:
            return None
    else:
        if len(by_stem) < 2:
            return None
        wrong = list(cf.variants)

    occurrences: list[Occurrence] = []
    for t in wrong:
        for rid, q in cf.variants[t]:
            occurrences.append(Occurrence(requirement_id=rid, quote=q, location=requirement_location(idx[rid])))
    if not occurrences:
        return None
    ids = list(dict.fromkeys(o.requirement_id for o in occurrences if o.requirement_id))
    shown_ids = [idx[i].doc_id if idx[i].doc_id != NO_DOC_ID else i for i in ids]
    variants_txt = "; ".join(
        f"«{t}» ({', '.join(dict.fromkeys(idx[r].doc_id if idx[r].doc_id != NO_DOC_ID else r for r, _ in cf.variants[t]))})"
        for t in wrong
    )
    label, _ = glossary_text(doc, seg)
    if cf.glossary_term:
        expl = (f"Понятие «{cf.concept}» в глоссарии называется «{cf.glossary_term}», но в требованиях используются "
                f"другие названия: {variants_txt}. Читатель может решить, что это разные роли/объекты.")
        fix = f"Используйте во всех требованиях термин «{cf.glossary_term}» или добавьте синонимы в глоссарий."
    else:
        expl = (f"Понятие «{cf.concept}» названо по-разному: {variants_txt}; в глоссарии термин не определён.")
        fix = "Выберите один термин, определите его в глоссарии и используйте во всех требованиях."
    location = ", ".join(shown_ids) + (f"; глоссарий — раздел «{label}»" if label else "")
    v = _set_violation("несогласованность терминологии", occurrences[0].quote, location, expl, fix,
                       related=ids, occurrences=occurrences, severity="major")
    return v


# ---------------------------------------------------------------- 5. полнота


@lru_cache(maxsize=None)
def load_checklist() -> tuple[dict, ...]:
    data = yaml.safe_load((DATA_DIR / "completeness_checklist.yaml").read_text(encoding="utf-8"))
    return tuple(data["aspects"])


class _Aspect(BaseModel):
    id: str
    status: str
    quotes: list[str] = Field(default_factory=list)
    missing_items: list[str]  # обязательно: конкретные отсутствующие элементы; пусто у partial/missing → отброс
    comment: str = ""


class _CompletenessResponse(BaseModel):
    aspects: list[_Aspect]


def _norm_status(s: str) -> str:
    v = fold(s)
    if "not_applicable" in v or "неприменим" in v or "not applicable" in v or v.strip() in {"n/a", "na"}:
        return "not_applicable"
    if "partial" in v or "частич" in v:
        return "partial"
    if "missing" in v or "отсутств" in v or "не покрыт" in v or v.strip() in {"нет", "no", "absent"}:
        return "missing"
    return "covered"


def expected_section(seg: SegmentationResult, patterns: list[str]) -> Optional[Section]:
    for pat in patterns:
        rx = re.compile(pat)
        matches = [s for s in seg.sections if rx.search(fold(s.title))]
        if matches:
            return matches[-1]
    return None


def _document_text_for_llm(doc: Document, seg: SegmentationResult) -> str:
    text = re.sub(r"\n{3,}", "\n\n", doc.text.replace("**", ""))
    if len(text) <= DOC_TEXT_MAX_CHARS:
        return text
    outline = "\n".join("  " * (s.level - 1) + s.heading for s in seg.sections)
    reqs = "\n".join(f"[{r.report_id}] {r.text}" for r in seg.requirements)
    return f"Структура документа:\n{outline}\n\nТребования:\n{reqs}"[: DOC_TEXT_MAX_CHARS * 2]


@dataclass
class AspectResult:
    id: str
    name: str
    status: str  # covered | partial | missing | not_applicable
    missing_items: list[str] = field(default_factory=list)
    reason: str = ""  # обоснование «неприменимо» (масштаб документа)
    violation: Optional[Violation] = None


def check_completeness(doc: Document, seg: SegmentationResult, llm: LLMClient, stats: SetCheckStats,
                       single: Optional[list[Violation]] = None) -> tuple[list[Violation], list[AspectResult]]:
    """Полнота по чек-листу. Находка отбрасывается, если LLM не назвала конкретных отсутствующих
    элементов (missing_items). «Частично», опирающееся только на требования с дефектами шага 6, —
    ссылка see_also на эти требования (не отдельное нарушение в сводке)."""
    aspects = load_checklist()
    ids = [a["id"] for a in aspects]
    system = (PROMPTS_DIR / "set_completeness.md").read_text(encoding="utf-8")
    checklist = "\n".join(f"- {a['id']}: {a['name']} — {a['description']}" for a in aspects)
    user = (f"Чек-лист ({len(aspects)} аспектов):\n{checklist}\n\n"
            f"Документ «{doc.name}»:\n<<<\n{_document_text_for_llm(doc, seg)}\n>>>\n\n"
            f"Верни ровно {len(aspects)} элементов aspects, id: {', '.join(ids)}.")

    def validate(data: dict[str, Any]) -> Optional[str]:
        got = {a["id"].strip() for a in data.get("aspects", [])}
        missing = [i for i in ids if i not in got]
        return f"нет аспектов: {', '.join(missing)}. Верни все аспекты чек-листа." if missing else None

    def process(data: dict[str, Any]) -> tuple[list[tuple[str, str, list[tuple[str, int]], list[str]]], list[str]]:
        items, bad = [], []
        for a in data.get("aspects", []):
            if a["id"].strip() not in ids:
                continue
            quotes = []
            for q in a.get("quotes", []):
                found = _verify_doc(doc, q)
                if found:
                    quotes.append(found)
                else:
                    bad.append(q)
            missing_items = [_clean(x) for x in a.get("missing_items", []) if _clean(x or "")]
            items.append((a["id"].strip(), _norm_status(a["status"]), quotes, missing_items,
                          _clean(a.get("comment") or "")))
        return items, bad

    results = _ask(llm, stats, system, user, _CompletenessResponse, process, key=lambda x: x[0],
                   validate=validate, what="Полнота")
    by_id = {}
    for item in results:
        by_id.setdefault(item[0], item)

    defective = {v.requirement_id for v in (single or []) if v.requirement_id}
    checked = "; ".join(s.label for s in seg.sections if s.level <= 2) or "—"
    out: list[Violation] = []
    res: list[AspectResult] = []
    for a in aspects:
        _, status, quotes, missing_items, comment = by_id.get(a["id"], (a["id"], "missing", [], [], ""))
        if status == "not_applicable" and not comment:
            stats.note(f"Полнота: аспект «{a['name']}» — «неприменимо» без обоснования, считается отсутствующим")
            status = "missing"
        ar = AspectResult(a["id"], a["name"], status, missing_items,
                          reason=comment if status == "not_applicable" else "")
        res.append(ar)
        if status in ("covered", "not_applicable"):  # «неприменимо» — не нарушение
            continue
        if not missing_items:
            stats.note(f"Полнота: аспект «{a['name']}» ({status}) без конкретных отсутствующих элементов — "
                       "находка отброшена")
            ar.status = "covered"
            continue
        lacking = "; ".join(missing_items)
        sec = expected_section(seg, a.get("sections", []))
        if status == "partial" and quotes:
            q, off = quotes[0]
            location, _ = _place(doc, seg, off)
            occs = [Occurrence(requirement_id=_place(doc, seg, o)[1], quote=qq, location=_place(doc, seg, o)[0])
                    for qq, o in quotes]
            related = list(dict.fromkeys(o.requirement_id for o in occs if o.requirement_id))
            v = _set_violation(
                "неполнота", q, location, f"Аспект «{a['name']}» описан частично. Не хватает: {lacking}.",
                a["fix"], severity="minor", aspect=a["name"], related=related, occurrences=occs,
            )
            # аспект держится только на требованиях, у которых уже есть дефекты шага 6
            if related and len(related) == len(occs) and all(r in defective for r in related):
                v.see_also = ", ".join(related)
                v.explanation += f" Причина — дефекты требований {v.see_also} (см. проверку требований)."
            out.append(v)
            ar.violation = v
            continue
        severity = a.get("severity_missing", "major") if status == "missing" else "minor"
        what = "не описан" if status == "missing" else "описан частично"
        expl = f"Аспект «{a['name']}» {what}. Не хватает: {lacking}."
        if sec is not None:
            location, quote = _section_location(sec), sec.heading
            expl += f" Ожидается в разделе «{sec.label}»."
        else:
            location, quote = "Документ целиком", ""
            expl += f" Проверены разделы: {checked}."
        v = _set_violation("неполнота", quote, location, expl, a["fix"], severity=severity, aspect=a["name"])
        out.append(v)
        ar.violation = v
    return out, res


# ---------------------------------------------------------------- публичный API


SET_CHECKS = ("pairs", "terminology", "completeness")  # что можно отключить в веб-интерфейсе


def check(doc: Document, seg: SegmentationResult, llm: Optional[LLMClient],
          single_violations: Optional[list[Violation]] = None,
          skip: frozenset[str] = frozenset()) -> SetCheckResult:
    """Проверка набора. llm=None — только детерминированные проверки.
    skip — отключённые пользователем LLM-проверки из SET_CHECKS (по умолчанию выполняются все)."""
    single = [v.model_copy() for v in (single_violations or [])]
    stats = SetCheckStats()
    violations: list[Violation] = deterministic(doc, seg)
    aspects: dict[str, str] = {}
    aspect_results: list[AspectResult] = []

    # пары, терминология и полнота независимы — при наличии LLM идут одновременно
    # (общий лимит одновременных запросов задаёт LLMClient)
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_pairs = pool.submit(find_pairs, doc, seg, llm, single, stats) if "pairs" not in skip else None
        f_terms = (pool.submit(find_terminology, doc, seg, llm, stats)
                   if llm is not None and "terminology" not in skip else None)
        f_comp = (pool.submit(check_completeness, doc, seg, llm, stats, single)
                  if llm is not None and "completeness" not in skip else None)
        pairs = f_pairs.result() if f_pairs else []
        concepts = f_terms.result() if f_terms else []
        comp_vs, aspect_results = f_comp.result() if f_comp else ([], [])

    pair_vs = [(pf, pair_violation(pf, seg)) for pf in pairs]
    violations += [v for _, v in pair_vs]

    concept_vs: list[Violation] = []
    for cf in concepts:
        v = terminology_violation(cf, doc, seg)
        if v is not None:
            concept_vs.append(v)
    violations += concept_vs
    violations += comp_vs
    aspects = {a.id: a.status for a in aspect_results}

    for i, v in enumerate(violations, start=1):
        v.id = f"S-{i:02d}"

    # нарушения шага 6, уже учтённые на уровне набора, — ссылка вместо двойного счёта
    for v in single:
        if v.criterion == "противоречие":
            for pf, sv in pair_vs:
                if pf.kind == "противоречие" and v.requirement_id in (pf.a, pf.b):
                    _link(v, sv)
                    break
        elif v.criterion == "несогласованность терминологии":
            for sv in concept_vs:
                if v.requirement_id in sv.related_requirement_ids:
                    _link(v, sv)
                    break
    return SetCheckResult(violations=violations, single_violations=single, stats=stats, aspects=aspects,
                          aspect_results=aspect_results)


def _link(v: Violation, sv: Violation) -> None:
    v.see_also = sv.id
    if not v.explanation.startswith("См."):
        kind = "противоречие" if sv.criterion == "противоречие" else "терминологию набора"
        v.explanation = f"См. {kind} {sv.id}. {v.explanation}"
