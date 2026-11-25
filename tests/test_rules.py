"""Тесты детерминированных правил (rules.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from validator import rules
from validator.loader import load_document
from validator.models import Document, Page, Requirement
from validator.quote_verify import locate
from validator.segmenter import segment

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
from validator.evaluation import run  # noqa: E402


def _single(text: str, doc_id: str = "FR-01", section: str = "3.1 Функции"):
    line = f"- **{doc_id}.** {text}"
    doc = Document(name="t.md", path="t.md", format="md", text=line, pages=[Page(number=1, start=0, end=len(line))])
    req = Requirement(report_id=doc_id, doc_id=doc_id, section=section, text=text, start=0, end=len(line))
    return rules.check_requirement(doc, req)


def _crit(violations) -> set[str]:
    return {v.criterion for v in violations}


# ---------------------------------------------------------------- синтетика


@pytest.mark.parametrize("word", ["быстро", "быстрый", "быстрым", "Быстрая", "удобно", "удобный", "корректно",
                                  "оптимально", "интуитивно", "современный", "надёжной", "user-friendly", "fast"])
def test_vague_word_forms(word):
    v = _single(f"Система должна быть {word}.")
    assert "неоднозначность" in _crit(v)
    assert "непроверяемость" in _crit(v)  # нет чисел с единицами
    amb = next(x for x in v if x.criterion == "неоднозначность")
    assert word.lower() in amb.quote.lower() and amb.source == "rule"


def test_vague_with_measure_is_only_ambiguity():
    v = _single("Система должна быстро отвечать — не более 2 секунд для 95% запросов.")
    assert _crit(v) == {"неоднозначность"}


@pytest.mark.parametrize("text", [
    "Минимальная сумма перевода — 100 тенге.",
    "Максимальная сумма одного перевода составляет 1 000 000 тенге.",
    "Система должна блокировать вход на 30 минут после 5 неверных попыток.",
    "Приложение должно поддерживать iOS версии 15 и выше и Android версии 9 и выше.",
    "Система должна шифровать персональные данные алгоритмом AES-256.",
    "Перед подтверждением система должна показать имя, сумму и комиссию; перевод выполняется после нажатия кнопки «Подтвердить».",
    "Система должна отображать доступный остаток на счёте.",
])
def test_no_false_positives(text):
    assert _single(text) == []


def test_min_max_without_number():
    v = _single("Система должна обеспечивать максимальную скорость обработки.")
    assert "непроверяемость" in _crit(v)


@pytest.mark.parametrize("text, word", [
    ("Поддерживаются форматы PDF, XLSX и т.д.", "и т.д."),
    ("Отчёт в форматах CSV, JSON etc.", "etc."),
    ("Система должна по возможности уведомлять клиента.", "по возможности"),
    ("При необходимости система должна отправлять SMS.", "При необходимости"),
])
def test_open_lists_and_weak(text, word):
    v = _single(text)
    assert any(word.lower() in x.quote.lower() and x.criterion == "неоднозначность" for x in v)


def test_singular():
    # «и/или» — неоднозначность (неясно, оба варианта или один), а не неатомарность
    v = _single("Клиент должен иметь возможность скачать и/или распечатать выписку за 12 месяцев.")
    assert any(x.criterion == "неоднозначность" and "и/или" in x.quote for x in v)
    assert any(x.criterion == "неоднозначность" and "and/or" in x.quote
               for x in _single("The Approver shall be able to approve and/or reject expense items."))
    assert "неатомарность" in _crit(_single("Система должна хранить логи 90 дней и должна архивировать их ежемесячно."))
    v = _single("Клиент должен иметь возможность создать шаблон, изменить шаблон, удалить шаблон и отправить платёж по шаблону.")
    s = next(x for x in v if x.criterion == "неатомарность")
    assert s.quote.startswith("создать шаблон") and "отправить" in s.explanation
    # два действия — не составное
    assert "неатомарность" not in _crit(_single("Система должна обработать ошибку и сообщить о ней за 1 секунду."))


@pytest.mark.parametrize("text", ["Комиссия составляет TBD %.", "Лимит уточняется.", "Срок будет определён позднее.",
                                  "Формат ответа: ???", "Порог: TBA."])
def test_placeholders(text):
    v = _single(text)
    assert any(x.criterion == "неполнота" and x.severity == "critical" for x in v)


@pytest.mark.parametrize("text, word", [
    ("Данные должны храниться в PostgreSQL 15.", "PostgreSQL"),
    ("События передаются через RabbitMQ.", "RabbitMQ"),
    ("Сервер работает под Ubuntu 22.04.", "Ubuntu"),
    ("Кнопка должна быть красной.", "красной"),
    ("Цвет фона — #FFAA00.", "#FFAA00"),
    ("Логотип располагается в левом верхнем углу экрана.", "в левом верхнем углу"),
])
def test_implementation(text, word):
    v = [x for x in _single(text) if x.criterion == "проектное решение"]
    assert v and word in v[0].quote


def test_nfr_without_units():
    v = _single("Сервис должен выдерживать высокую нагрузку.", doc_id="NFR-01", section="4.1 Производительность")
    assert any(x.criterion == "непроверяемость" and "Нефункциональное" in x.explanation for x in v)
    v2 = _single("Время отклика — не более 300 мс при 200 запросах в секунду.", doc_id="NFR-02", section="4.1 Производительность")
    assert v2 == []


# ---------------------------------------------------------------- фикстуры


@pytest.mark.parametrize("name", ["sample_requirements.pdf", "sample_requirements.md"])
def test_fixture_against_expected(name):
    _, _, scores = run(FIX / name, ["rules"])
    r = scores["rules"]
    assert r.clean_fp == [], [(v.requirement_id, v.criterion, v.quote) for v in r.clean_fp]
    caught = {(e["req_id"], e["criterion"]) for e in r.caught}
    must = {
        ("FR-02", "неоднозначность"), ("FR-02", "непроверяемость"), ("FR-04", "неоднозначность"),
        ("FR-09", "неатомарность"), ("FR-10", "неполнота"), ("FR-11", "проектное решение"),
        ("FR-12", "проектное решение"), ("FR-13", "неоднозначность"), ("FR-15", "неполнота"),
        ("FR-16", "неоднозначность"), ("FR-17", "неоднозначность"), ("FR-17", "непроверяемость"),
        ("FR-19", "непроверяемость"), ("NFR-01", "неоднозначность"), ("NFR-01", "непроверяемость"),
        ("NFR-03", "непроверяемость"), ("NFR-04", "проектное решение"), ("NFR-06", "неоднозначность"),
        ("NFR-06", "непроверяемость"), (None, "неполнота"),
    }
    assert must <= caught, must - caught
    assert len(r.caught) >= 20


def test_fixture_violations_are_grounded():
    doc = load_document(FIX / "sample_requirements.pdf")
    seg = segment(doc)
    found = rules.check(doc, seg.requirements) + rules.check_set(doc, seg)
    by_id = {r.report_id: r for r in seg.requirements}
    for v in found:
        assert v.source == "rule" and v.quote and v.fix_suggestion and v.standard_ref.startswith("ISO/IEC/IEEE 29148")
        assert locate(v.quote, doc.text) is not None, v.quote
        if v.requirement_id:
            req = by_id[v.requirement_id]
            assert v.location.startswith(req.doc_id) and f"стр. {req.page}" in v.location
            assert locate(v.quote, doc.text, req.start, req.end) is not None  # цитата из текста этого требования
        else:
            assert "раздел «2.2 Ограничения и допущения»" in v.location


def test_section_refs():
    doc = load_document(FIX / "sample_requirements.md")
    seg = segment(doc)
    refs = rules.check_section_refs(doc, seg)
    assert len(refs) == 1 and refs[0].requirement_id == "FR-15" and "7.3" in refs[0].quote
    # «разделов 3 и 4» в п.5 — существующие разделы, не дефект; без нумерации разделов проверка молчит
    unnumbered = segment(load_document(FIX / "sample_unnumbered_headings.pdf"))
    assert rules.check_section_refs(load_document(FIX / "sample_unnumbered_headings.pdf"), unnumbered) == []
