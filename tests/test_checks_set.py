"""Тесты checks_set: детерминированные проверки и LLM-части с фейковым LLM (офлайн)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import pytest

from validator import checks_set
from validator.llm.base import LLMClient, RawResponse
from validator.loader import load_document
from validator.models import Document, Page, Requirement, SegmentationResult, Violation
from validator.quote_verify import locate
from validator.segmenter import segment

FIX = Path(__file__).parent / "fixtures"
ASPECT_IDS = [a["id"] for a in checks_set.load_checklist()]


class RouterLLM(LLMClient):
    """Фейковый LLM: ответ выбирается по типу промпта; ответы можно задать очередью на каждый тип."""

    provider = "fake"

    def __init__(self, pairs=None, terms=None, completeness=None):
        super().__init__("fake-model", use_cache=False, base_delay=0)
        self.queues: dict[str, list] = {"pairs": list(pairs or []), "terms": list(terms or []),
                                        "completeness": list(completeness or [])}
        self.calls: list[tuple[str, str]] = []

    def _request(self, system, messages, schema):
        user = [m.content for m in messages if m.role == "user"][-1]
        kind = ("pairs" if "Группа требований" in user else "terms" if "карту понятий" in system
                else "completeness")
        self.calls.append((kind, user))
        q = self.queues[kind]
        item = q.pop(0) if q else _default(kind)
        text = item(user) if callable(item) else item
        return RawResponse(text=text if isinstance(text, str) else json.dumps(text, ensure_ascii=False), model="fake")


def _default(kind: str) -> dict:
    if kind == "pairs":
        return {"contradictions": [], "duplicates": []}
    if kind == "terms":
        return {"concepts": []}
    return {"aspects": [{"id": i, "status": "covered", "quotes": [], "missing_items": [], "comment": ""}
                        for i in ASPECT_IDS]}


@pytest.fixture(scope="module")
def pdf():
    doc = load_document(FIX / "sample_requirements.pdf")
    return doc, segment(doc)


def _synthetic(ids_texts: list[tuple[str, str]], header: str = "") -> tuple[Document, SegmentationResult]:
    lines, reqs, pos = [], [], 0
    if header:
        lines.append(header)
        pos += len(header) + 1
    for i, (doc_id, text) in enumerate(ids_texts, start=1):
        line = f"- {doc_id}. {text}" if doc_id != "—" else f"- {text}"
        reqs.append(Requirement(report_id=doc_id if doc_id != "—" else f"R-{i:03d}", doc_id=doc_id, text=text,
                                start=pos, end=pos + len(line)))
        lines.append(line)
        pos += len(line) + 1
    text = "\n".join(lines)
    doc = Document(name="t.md", path="t.md", format="md", text=text, pages=[Page(number=1, start=0, end=len(text))])
    return doc, SegmentationResult(requirements=reqs)


# ---------------------------------------------------------------- детерминированные


def test_ranking_missing_on_fixture(pdf):
    doc, seg = pdf
    v = checks_set.check_ranking(doc, seg)
    assert len(v) == 1 and v[0].criterion == "отсутствие ранжирования"
    assert v[0].quote == "3. Функциональные требования" and "стр. 2" in v[0].location
    assert locate(v[0].quote, doc.text) is not None


def test_ranking_present():
    doc, seg = _synthetic([("FR-01", "Система должна X. Приоритет: высокий."), ("FR-02", "Система должна Y.")])
    assert checks_set.check_ranking(doc, seg) == []


def test_traceability_duplicates_and_gaps():
    doc, seg = _synthetic([("FR-01", "Система должна A."), ("FR-02", "Система должна B."),
                           ("FR-02", "Система должна C."), ("FR-05", "Система должна D.")])
    vs = checks_set.check_traceability(doc, seg)
    texts = " ".join(v.explanation for v in vs)
    assert all(v.criterion == "нетрассируемость" for v in vs)
    assert "FR-02 используется повторно" in texts
    assert "FR-03, FR-04" in texts
    for v in vs:
        assert locate(v.quote, doc.text) is not None


def test_traceability_no_ids():
    doc = load_document(FIX / "sample_no_ids.md")
    seg = segment(doc)  # без LLM — modal, все doc_id = «—»
    vs = checks_set.check_traceability(doc, seg)
    assert len(vs) == 1 and "не имеет уникального идентификатора" in vs[0].explanation


def test_fixture_traceability_clean(pdf):
    doc, seg = pdf
    assert checks_set.check_traceability(doc, seg) == []


# ---------------------------------------------------------------- группы, пары, see_also


def test_topic_groups_keep_conflicting_pairs_together(pdf):
    _, seg = pdf
    groups = checks_set.topic_groups(seg)
    together = lambda a, b: any({a, b} <= {r.report_id for r in g} for g in groups)  # noqa: E731
    assert together("FR-07", "FR-18")
    # раздел ≤ 12 требований — одна группа целиком (все пары внутри раздела)
    by_sec = {}
    for r in seg.requirements:
        by_sec.setdefault(r.section, set()).add(r.report_id)
    small = [ids for ids in by_sec.values() if 2 <= len(ids) <= checks_set.GROUP_MAX]
    assert small and all(any(ids == {r.report_id for r in g} for g in groups) for ids in small)
    assert all(2 <= len(g) <= checks_set.GROUP_MAX for g in groups)


def _single_contradiction(rid: str, other: str, quote: str) -> Violation:
    return Violation(requirement_id=rid, criterion="противоречие", standard_ref="x", severity="critical",
                     quote=quote, location=rid, explanation=f"Конфликтует с {other}.", fix_suggestion="f", source="llm")


def test_pairs_from_llm_and_single_with_links(pdf):
    doc, seg = pdf

    def pairs_response(user: str):
        if "[FR-07]" in user and "[FR-18]" in user:
            return {"contradictions": [{
                "req_a": "FR-18", "quote_a": "Максимальная сумма одного перевода составляет 1 000 000 тенге",
                "req_b": "FR-07", "quote_b": "максимальная сумма одного перевода — 500 000 тенге",
                "explanation": "500 000 против 1 000 000 тенге.", "fix_suggestion": "Оставить одно значение."}],
                "duplicates": []}
        return _default("pairs")

    llm = RouterLLM(pairs=[pairs_response] * 20)
    single = [
        _single_contradiction("FR-05", "NFR-05", "после 10 минут бездействия"),
        _single_contradiction("NFR-05", "FR-05", "не менее 30 минут"),
        _single_contradiction("FR-07", "FR-18", "максимальная сумма одного перевода — 500 000 тенге"),
    ]
    res = checks_set.check(doc, seg, llm, single)
    contra = [v for v in res.violations if v.criterion == "противоречие"]
    assert len(contra) == 2  # одна запись на пару
    by_pair = {frozenset(v.related_requirement_ids): v for v in contra}
    s1 = by_pair[frozenset({"FR-07", "FR-18"})]
    assert s1.related_requirement_ids == ["FR-07", "FR-18"]  # в порядке документа
    assert [o.requirement_id for o in s1.occurrences] == ["FR-07", "FR-18"]
    for o in s1.occurrences:
        assert locate(o.quote, doc.text) is not None
    s2 = by_pair[frozenset({"FR-05", "NFR-05"})]  # только из шага 6
    assert {o.quote for o in s2.occurrences} == {"после 10 минут бездействия", "не менее 30 минут"}
    # нумерация и ссылки
    assert [v.id for v in res.violations] == [f"S-{i:02d}" for i in range(1, len(res.violations) + 1)]
    links = {v.requirement_id: v.see_also for v in res.single_violations}
    assert links["FR-05"] == links["NFR-05"] == s2.id and links["FR-07"] == s1.id
    assert res.single_violations[0].explanation.startswith(f"См. противоречие {s2.id}")


def test_bad_pair_quote_retried_then_dropped(pdf):
    doc, seg = pdf
    bad = {"contradictions": [{"req_a": "FR-07", "quote_a": "выдуманная цитата которой нет", "req_b": "FR-18",
                               "quote_b": "суточный лимит переводов", "explanation": "e"}], "duplicates": []}

    def responder(user):
        return bad if "[FR-07]" in user else _default("pairs")

    llm = RouterLLM(pairs=[responder] * 20)
    res = checks_set.check(doc, seg, llm, [])
    assert not [v for v in res.violations if v.criterion == "противоречие"]
    assert res.stats.quote_retries >= 1 and res.stats.dropped_quotes >= 1


# ---------------------------------------------------------------- терминология


def test_terminology_uses_glossary_even_if_llm_omits_it(pdf):
    doc, seg = pdf
    terms = {"concepts": [{
        "concept": "отправитель перевода", "glossary_term": None,
        "variants": [
            {"term": "Клиент", "occurrences": [{"req_id": "FR-06", "quote": "позволять Клиенту выполнить Перевод"}]},
            {"term": "плательщик", "occurrences": [{"req_id": "FR-14", "quote": "отправить плательщику и бенефициару"}]},
        ]}, {
        "concept": "клиент банка", "glossary_term": "Клиент",
        "variants": [
            {"term": "Пользователь", "occurrences": [{"req_id": "FR-04", "quote": "Пользователь должен иметь возможность"},
                                                     {"req_id": "NFR-05", "quote": "Сессия пользователя"}]},
            {"term": "Абонент", "occurrences": [{"req_id": "FR-09", "quote": "Абонент должен иметь возможность"}]},
        ]}]}
    llm = RouterLLM(terms=[terms])
    single = [Violation(requirement_id="FR-04", criterion="несогласованность терминологии", standard_ref="x",
                        severity="minor", quote="Пользователь", location="FR-04", explanation="e",
                        fix_suggestion="f", source="llm")]
    res = checks_set.check(doc, seg, llm, single)
    tv = [v for v in res.violations if v.criterion == "несогласованность терминологии"]
    assert len(tv) == 2
    sender = next(v for v in tv if "отправитель" in v.explanation)
    assert [o.requirement_id for o in sender.occurrences] == ["FR-14"]  # FR-06 использует термин глоссария
    assert "«Клиент»" in sender.explanation
    client = next(v for v in tv if "клиент банка" in v.explanation)
    assert {o.requirement_id for o in client.occurrences} == {"FR-04", "NFR-05", "FR-09"}
    assert res.single_violations[0].see_also == client.id


# ---------------------------------------------------------------- полнота


def _aspects(**status):
    return {"aspects": [{"id": i, "status": status.get(i, "covered"), "quotes": [],
                         "missing_items": ["конкретный элемент"] if status.get(i) else [], "comment": ""}
                        for i in ASPECT_IDS]}


def test_completeness_locations_and_severity(pdf):
    doc, seg = pdf
    resp = _aspects(audit="missing", security="missing", backup_recovery="missing")
    resp["aspects"][ASPECT_IDS.index("availability")] = {
        "id": "availability", "status": "partial", "quotes": ["Система должна быть надёжной и доступной 24/7"],
        "missing_items": ["процент доступности"], "comment": ""}
    llm = RouterLLM(completeness=[resp])
    res = checks_set.check(doc, seg, llm, [])
    comp = {v.aspect: v for v in res.violations if v.aspect}
    audit = comp["Аудит и журналирование"]
    assert audit.quote == "4.3 Безопасность" and audit.location == "раздел «4.3 Безопасность», стр. 3"
    assert audit.severity == "major"
    assert comp["Безопасность и аутентификация"].severity == "critical"
    assert comp["Резервирование и восстановление (RPO/RTO)"].location.startswith("раздел «4.2 Надёжность»")
    avail = comp["Доступность и надёжность"]
    assert avail.severity == "minor" and avail.location.startswith("NFR-03")
    assert "процент доступности" in avail.explanation and avail.see_also is None
    assert res.aspects["audit"] == "missing" and res.aspects["performance"] == "covered"


def test_completeness_missing_aspect_id_retries(pdf):
    doc, seg = pdf
    partial = _aspects()
    partial["aspects"] = partial["aspects"][:-1]
    llm = RouterLLM(completeness=[partial, _aspects()])
    checks_set.check(doc, seg, llm, [])
    comp_calls = [u for k, u in llm.calls if k == "completeness"]
    assert len(comp_calls) == 2 and "нет аспектов: acceptance" in comp_calls[1]


def test_completeness_whole_document_when_no_section():
    doc, seg = _synthetic([("FR-01", "Система должна выполнять перевод за 2 секунды.")])
    llm = RouterLLM(completeness=[_aspects(monitoring="missing")])
    res = checks_set.check(doc, seg, llm, [])
    v = next(v for v in res.violations if v.aspect and "Мониторинг" in v.aspect)
    assert v.location == "Документ целиком" and v.quote == "" and "Проверены разделы" in v.explanation


def test_completeness_dropped_without_missing_items(pdf):
    doc, seg = pdf
    resp = _aspects(monitoring="missing", constraints="partial")
    for a in resp["aspects"]:
        if a["id"] == "constraints":
            a["missing_items"] = []
    res = checks_set.check(doc, seg, RouterLLM(completeness=[resp]), [])
    names = {v.aspect for v in res.violations if v.aspect}
    assert any("Мониторинг" in n for n in names) and not any("Ограничения" in n for n in names)
    assert res.aspects["constraints"] == "covered"
    assert any("отброшена" in m for m in res.stats.log)


def test_partial_on_defective_requirements_links_see_also(pdf):
    doc, seg = pdf
    resp = _aspects()
    resp["aspects"][ASPECT_IDS.index("availability")] = {
        "id": "availability", "status": "partial", "quotes": ["Система должна быть надёжной и доступной 24/7"],
        "missing_items": ["процент доступности"], "comment": ""}
    single = [Violation(requirement_id="NFR-03", criterion="непроверяемость", standard_ref="x", severity="critical",
                        quote="надёжной и доступной 24/7", location="NFR-03", explanation="e", fix_suggestion="f",
                        source="llm")]
    res = checks_set.check(doc, seg, RouterLLM(completeness=[resp]), single)
    v = next(v for v in res.violations if v.aspect == "Доступность и надёжность")
    assert v.see_also == "NFR-03" and v.id and v.id.startswith("S-")


@pytest.mark.parametrize("term, quote, ok", [
    ("Заявка", "для 95% Заявок при нагрузке", True),
    ("Клиент", "позволять Клиенту выполнить", True),
    ("Абонент", "Клиент должен иметь возможность", False),
    ("user", "User sessions shall expire", True),
])
def test_term_in_quote_handles_declension(term, quote, ok):
    assert checks_set._term_in_quote(term, quote) is ok
