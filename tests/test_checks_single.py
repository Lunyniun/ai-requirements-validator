"""Тесты checks_single: офлайн с фейковым LLM + один live-тест целевых метрик."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Union

import pytest

from validator import checks_single, rules
from validator.config import ConfigError, load_settings
from validator.criteria import normalize_criterion
from validator.llm.base import LLMClient, RawResponse
from validator.loader import load_document
from validator.models import Violation
from validator.segmenter import segment

FIX = Path(__file__).parent / "fixtures"

Script = Union[str, Callable[[str], str]]


class FakeLLM(LLMClient):
    """Отдаёт заранее заданные ответы; запоминает последнее user-сообщение каждого вызова."""

    provider = "fake"

    def __init__(self, script: list[Script]):
        super().__init__("fake-model", use_cache=False, base_delay=0)
        self.script = list(script)
        self.prompts: list[str] = []

    def _request(self, system, messages, schema):
        last_user = [m.content for m in messages if m.role == "user"][-1]
        self.prompts.append(last_user)
        item = self.script.pop(0)
        text = item(last_user) if callable(item) else item
        return RawResponse(text=text, model="fake-model", prompt_tokens=1, completion_tokens=1)


def _resp(*verdicts) -> str:
    return json.dumps({"results": list(verdicts)}, ensure_ascii=False)


def _v(req_id, violations=()):
    return {"req_id": req_id, "status": "DEFECTS" if violations else "OK", "violations": list(violations)}


def _viol(criterion, quote, severity="minor"):
    return {"criterion": criterion, "severity": severity, "quote": quote,
            "explanation": "Пояснение дефекта.", "fix_suggestion": "Новая формулировка."}


@pytest.fixture(scope="module")
def md():
    doc = load_document(FIX / "sample_requirements.md")
    seg = segment(doc)
    return doc, seg


def _first(seg, n=3):
    return seg.model_copy(update={"requirements": seg.requirements[:n]})


# ---------------------------------------------------------------- офлайн


def test_happy_path_normalizes_criterion_severity_quote(md):
    doc, seg = md
    llm = FakeLLM([_resp(
        _v("FR-01"),
        _v("FR-02", [_viol("Verifiable", "«быстрым и удобным для Клиента»"), _viol("Неоднозначность", "быстрым и удобным")]),
        _v("FR-03"),
    )])
    res = checks_single.check(doc, _first(seg), llm)
    assert res.statuses == {"FR-01": "OK", "FR-02": "DEFECTS", "FR-03": "OK"}
    crit = {v.criterion: v for v in res.violations}
    assert set(crit) == {"непроверяемость", "неоднозначность"}
    v = crit["непроверяемость"]
    assert v.severity == "critical"  # политика кода, а не ответ модели
    assert v.standard_ref.startswith("ISO/IEC/IEEE 29148:2018 п.5.2.5 (Verifiable)")
    assert v.quote == "быстрым и удобным для Клиента" and v.source == "llm"
    assert v.location == "FR-02, раздел «3.1 Регистрация и аутентификация»"
    assert res.stats.batches == 1 and res.stats.dropped_quotes == 0


def test_missing_req_id_triggers_retry(md):
    doc, seg = md
    llm = FakeLLM([
        _resp(_v("FR-01"), _v("FR-02")),  # нет FR-03
        _resp(_v("FR-01"), _v("FR-02"), _v("FR-03")),
    ])
    res = checks_single.check(doc, _first(seg), llm)
    assert len(llm.prompts) == 2 and "FR-03" in llm.prompts[1] and "нет требований" in llm.prompts[1]
    assert set(res.statuses) == {"FR-01", "FR-02", "FR-03"}


def test_bad_quote_retried_once_then_fixed(md):
    doc, seg = md
    llm = FakeLLM([
        _resp(_v("FR-01"), _v("FR-02", [_viol("неоднозначность", "вход должен быть молниеносным")]), _v("FR-03")),
        _resp(_v("FR-01"), _v("FR-02", [_viol("неоднозначность", "быстрым и удобным")]), _v("FR-03")),
    ])
    res = checks_single.check(doc, _first(seg), llm)
    assert "ВНИМАНИЕ" in llm.prompts[1] and "молниеносным" in llm.prompts[1]
    assert res.stats.quote_retries == 1 and res.stats.dropped_quotes == 0
    assert [v.quote for v in res.violations] == ["быстрым и удобным"]


def test_bad_quote_dropped_after_retry_and_logged(md):
    doc, seg = md
    bad = _viol("неоднозначность", "фраза которой нет в требовании")
    good = _viol("непроверяемость", "быстрым и удобным")
    llm = FakeLLM([
        _resp(_v("FR-01"), _v("FR-02", [bad, good]), _v("FR-03", [_viol("неполнота", "на 30 минут после 5 подряд")])),
        _resp(_v("FR-01"), _v("FR-02", [bad, good]), _v("FR-03")),
    ])
    res = checks_single.check(doc, _first(seg), llm)
    assert res.stats.dropped_quotes == 1 and any("отброшена" in m for m in res.stats.log)
    # FR-02: берётся ответ повтора (валидная цитата сохранена); FR-03 — из первого ответа
    assert {(v.requirement_id, v.criterion) for v in res.violations} == {("FR-02", "непроверяемость"), ("FR-03", "неполнота")}


def test_quote_must_belong_to_its_requirement(md):
    doc, seg = md
    # цитата из FR-02, приписанная FR-01, — не принимается
    llm = FakeLLM([
        _resp(_v("FR-01", [_viol("неоднозначность", "быстрым и удобным")]), _v("FR-02"), _v("FR-03")),
        _resp(_v("FR-01", [_viol("неоднозначность", "быстрым и удобным")]), _v("FR-02"), _v("FR-03")),
    ])
    res = checks_single.check(doc, _first(seg), llm)
    assert res.violations == [] and res.stats.dropped_quotes == 1


def test_unknown_criterion_dropped(md):
    doc, seg = md
    llm = FakeLLM([_resp(_v("FR-01"), _v("FR-02", [_viol("стилистика", "быстрым и удобным")]), _v("FR-03"))])
    res = checks_single.check(doc, _first(seg), llm)
    assert res.violations == [] and res.stats.dropped_criteria == 1


@pytest.mark.parametrize("raw, expected", [
    ("Verifiable", "непроверяемость"), ("непроверяемость", "непроверяемость"), ("Ambiguity", "неоднозначность"),
    ("Singular / атомарность", "неатомарность"), ("Implementation-free", "проектное решение"),
    ("Consistent", "противоречие"), ("терминология", "несогласованность терминологии"),
    ("Feasible", "неосуществимость"), ("Complete (TBD)", "неполнота"), ("ерунда", None),
])
def test_normalize_criterion(raw, expected):
    assert normalize_criterion(raw) == expected


def test_merge_with_rules(md):
    doc, seg = md
    seg3 = _first(seg)
    rule_vs = rules.check(doc, seg3.requirements)
    rule_amb = next(v for v in rule_vs if v.requirement_id == "FR-02" and v.criterion == "неоднозначность")
    llm_vs = [
        Violation(requirement_id="FR-02", criterion="неоднозначность", standard_ref="x", severity="major",
                  quote="быстрым и удобным", location="FR-02", explanation="Очень подробное объяснение LLM " * 5,
                  fix_suggestion="Вход в приложение должен занимать не более [3] с.", source="llm"),
        Violation(requirement_id="FR-03", criterion="неполнота", standard_ref="x", severity="critical",
                  quote="на 30 минут", location="FR-03", explanation="e", fix_suggestion="f", source="llm"),
    ]
    merged = checks_single.merge_with_rules(rule_vs, llm_vs, doc, seg3)
    amb = [v for v in merged if v.requirement_id == "FR-02" and v.criterion == "неоднозначность"]
    assert len(amb) == 1 and amb[0].source == "rule+llm"
    assert amb[0].quote == rule_amb.quote and amb[0].fix_suggestion.startswith("Вход в приложение")
    assert amb[0].explanation.startswith("Очень подробное")
    assert any(v.source == "llm" and v.requirement_id == "FR-03" for v in merged)
    assert any(v.source == "rule" and v.criterion == "непроверяемость" for v in merged)  # без пары в LLM
    assert len(merged) == len(rule_vs) + 1


def test_batches_and_context(md):
    doc, seg = md
    batches = checks_single.make_batches(seg.requirements)
    assert [len(b) for b in batches] == [7, 7, 7, 5]
    assert all(5 <= len(b) <= 8 for b in batches)
    ctx = checks_single.build_context(doc, seg)
    assert "Техническое задание" in ctx and "3.2 Переводы" in ctx and "Клиент — физическое лицо" in ctx
    stems = checks_single._stem_sets(seg.requirements)
    by_id = {r.report_id: r for r in seg.requirements}
    rel = checks_single.related_requirements([by_id["FR-07"]], seg.requirements, stems)
    assert "FR-18" in [r.report_id for r in rel]
    rel = checks_single.related_requirements([by_id["FR-05"]], seg.requirements, stems)
    assert "NFR-05" in [r.report_id for r in rel]
    prompt = checks_single.build_user_prompt(ctx, batches[0], rel)
    assert "Связанные требования" in prompt and "ровно 7 элементов" in prompt


# ---------------------------------------------------------------- live (реальный API, кэшируется)


@pytest.mark.llm
def test_live_combined_targets():
    try:
        settings = load_settings()
    except ConfigError:
        pytest.skip("LLM-ключ не настроен")
    from validator.evaluation import run
    from validator.llm import get_client

    llm = get_client(settings)
    _, _, scores = run(FIX / "sample_requirements.pdf", ["combined"], llm)
    s = scores["combined"]
    missed = [f"{e['req_id']} {e['criterion']}" for e in s.missed]
    got, total = s.recall("req")
    assert got / total >= 0.9, missed
    got, total = s.recall("set")
    assert got >= 6, missed  # набор ≥ 6/7
    got, total = s.recall("all")
    assert got >= 33, missed  # всего ≥ 33/35
    assert len(s.clean_fp) <= 1, [(v.requirement_id, v.criterion, v.quote) for v in s.clean_fp]
    assert all(v.id and v.id.startswith("S-") for v in s.found if v.requirement_id is None)
    for v in s.found:
        assert v.source in {"rule", "llm", "rule+llm"} and v.quote
