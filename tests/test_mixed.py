"""Смешанный режим разбиения: требования с ID + разделы без ID (спецификация API, таблицы параметров)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from validator.checks_set import topic_groups
from validator.llm.base import LLMClient, RawResponse
from validator.loader import load_document
from validator.segmenter import segment

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"

DOC = """# Сервис лимитов

## Функциональные требования
* **FR-1.** Клиент задаёт лимит от 1 до 100 единиц.
* **FR-2.** По умолчанию лимит выключен.
* **FR-3.** При достижении лимита клиент получает уведомление.

## Нефункциональные требования
Сервис отправляет уведомление в течение минуты после события. Время ответа API не превышает двух секунд.

## Спецификация метода

### Общие параметры

| Поле | Значение |
| :--- | :--- |
| **REST type** | GET |
| **Author** | Команда |

### Логика работы метода
1. Проверить сессию пользователя.
2. Сохранить лимит и вернуть результат.

### Параметры запроса

| Parameter | Format | Mandatory | Description |
| :--- | :--- | :--- | :--- |
| `limit` | integer | Да | Значение лимита в единицах |
| `enabled` | integer | Да | Признак включения уведомления |

### Ответ
Если результат 200 или 201 — успешный. Для чужого ресурса возвращается 404.
"""

QUOTES = [
    "Сервис отправляет уведомление в течение минуты после события.",
    "Время ответа API не превышает двух секунд.",
    "| **REST type** | GET |",
    "1. Проверить сессию пользователя.",
    "Сохранить лимит и вернуть результат.",
    "`limit` | integer | Да",  # часть строки — код расширит до строки целиком
    "| `enabled` | integer | Да | Признак включения уведомления |",
    "Если результат 200 или 201 — успешный.",
    "Для чужого ресурса возвращается 404.",
    "Этой фразы в документе нет.",
]


class SegLLM(LLMClient):
    provider = "fake"

    def __init__(self, quotes=QUOTES):
        super().__init__("fake", use_cache=False, base_delay=0)
        self.quotes, self.users = quotes, []

    def _request(self, system, messages, schema):
        user = [m.content for m in messages if m.role == "user"][-1]
        self.users.append((system, user))
        items = [{"quote": q, "doc_id": None} for q in self.quotes if q in user or "нет" in q]
        return RawResponse(text=json.dumps({"requirements": items}, ensure_ascii=False), model="fake")


class FailLLM(LLMClient):
    provider = "fake"

    def __init__(self):
        super().__init__("fake", use_cache=False, base_delay=0)

    def _request(self, system, messages, schema):
        pytest.fail("смешанный режим не должен вызывать LLM на этом документе")


@pytest.fixture()
def doc(tmp_path):
    p = tmp_path / "api.md"
    p.write_text(DOC, encoding="utf-8")
    return load_document(p)


def test_param_table_is_not_requirement_table(doc):
    seg = segment(doc)  # без LLM: только ID; таблица параметров не превращается в «требования»
    assert [r.report_id for r in seg.requirements] == ["FR-1", "FR-2", "FR-3"]
    assert seg.method == "regex"


def test_mixed_mode(doc):
    llm = SegLLM()
    seg = segment(doc, llm)
    assert seg.method == "mixed"
    ids = [r.report_id for r in seg.requirements]
    assert ids[:3] == ["FR-1", "FR-2", "FR-3"] and ids[3:] == [f"R-{i:03d}" for i in range(1, 10)]
    by_text = {r.text: r for r in seg.requirements}
    # строка таблицы — целиком, с колонками в атрибутах и путём раздела
    row = by_text["`limit` | integer | Да | Значение лимита в единицах"]
    assert row.attributes["Колонки таблицы"] == "Parameter | Format | Mandatory | Description"
    assert row.attributes["Строка таблицы"] == "limit"
    assert row.section == "Спецификация метода › Параметры запроса"
    assert DOC[row.start : row.end] == row.text  # позиция точно по документу
    # маркер списка снят, строка «Author» и заголовки не попали, ненайденная цитата отброшена
    assert "Проверить сессию пользователя." in by_text
    assert not any("Author" in t or "Этой фразы" in t for t in by_text)
    assert any("не найдена" in w for w in seg.warnings)
    # служебная пометка разделов в запросе, ID-раздел в LLM не отправлялся
    system, user = llm.users[0]
    assert "РЕЖИМ ДОПОЛНЕНИЯ" in system and "### Раздел: Спецификация метода › Логика работы метода" in user
    assert "FR-1." not in user


def test_mixed_groups_cover_neighbours(doc):
    seg = segment(doc, SegLLM())
    groups = topic_groups(seg)
    ids = {r.report_id for r in seg.requirements}
    rest = next(r.report_id for r in seg.requirements if r.text.startswith("REST type"))
    codes = [r.report_id for r in seg.requirements if "200 или 201" in r.text or "404" in r.text]
    assert any({rest, *codes} <= {r.report_id for r in g} for g in groups)
    assert set().union(*({r.report_id for r in g} for g in groups)) == ids


@pytest.mark.parametrize("path", [FIX / "sample_requirements.md", FIX / "sample_requirements.pdf",
                                  FIX / "holdout" / "holdout_table.docx", FIX / "holdout" / "holdout_en.md"])
def test_mixed_not_triggered_on_documents_with_ids(path):
    seg = segment(load_document(path), FailLLM())
    assert seg.method in {"regex", "table"}


def test_secret_scan_ignores_curl_placeholder(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from export_replay import scan_secrets

    (tmp_path / "a.json").write_text(json.dumps({"data": {"quote": 'curl -H "Authorization: Bearer $TOKEN"',
                                                          "x": "api_key: <пусто>"}}), encoding="utf-8")
    assert scan_secrets(tmp_path, []) == []
    (tmp_path / "b.json").write_text('{"h": "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9abcdefghijk"}',
                                     encoding="utf-8")
    assert scan_secrets(tmp_path, []) and scan_secrets(tmp_path, ["eyJhbGci"])


# ---------------------------------------------------------------- объединение пар набора


def _pf(kind, a, b, qa, qb, expl="Разные значения."):
    from validator.checks_set import PairFinding

    return PairFinding(kind, a, b, qa, qb, expl, "")


def test_merge_pairs_star_not_chain():
    from validator.checks_set import SetCheckStats, _merge_pairs

    pairs = [
        _pf("противоречие", "R-1", "R-2", "Сохранение порога", "GET"),
        _pf("противоречие", "R-1", "R-3", "Сохранение порога", "curl -G"),
        _pf("противоречие", "R-3", "R-4", "--data amount", "тип integer"),  # другая цитата в R-3 — отдельно
        _pf("дублирование", "R-1", "R-2", "Сохранение порога", "GET"),  # та же пара — уже противоречие
        _pf("противоречие", "R-5", "R-6", "401", "тело 401", "Это не конфликт значений."),
    ]
    out = _merge_pairs(pairs, SetCheckStats())
    assert len(out) == 2 and all(p.kind == "противоречие" for p in out)
    star = next(p for p in out if p.more)
    assert {star.a, star.b, *(x for m in star.more for x in (m.a, m.b))} == {"R-1", "R-2", "R-3"}
