"""Тесты отчёта, пайплайна и CLI (офлайн: фейковый LLM отвечает по схеме)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from validator import cli, pipeline, report
from validator.checks_set import load_checklist
from validator.llm.base import LLMClient, RawResponse
from validator.models import Violation

FIX = Path(__file__).parent / "fixtures"
ASPECT_IDS = [a["id"] for a in load_checklist()]


class SchemaLLM(LLMClient):
    """Фейковый LLM: отвечает «по умолчанию» в зависимости от схемы ответа; FR-02 получает одно нарушение,
    FR-07↔FR-18 — противоречие, аудит — отсутствует."""

    provider = "fake"

    def __init__(self):
        super().__init__("fake-model", use_cache=False, base_delay=0)

    def _request(self, system, messages, schema):
        user = [m.content for m in messages if m.role == "user"][-1]
        name = schema.__name__
        if name == "BatchResponse":
            ids = re.search(r"req_id: (.+)\.\s*$", user.split("ВНИМАНИЕ")[0].strip()).group(1).split(", ")
            results = []
            for rid in ids:
                vs = []
                if rid == "FR-02":
                    vs = [{"criterion": "непроверяемость", "severity": "critical", "quote": "быстрым и удобным",
                           "explanation": "Нет измеримого критерия.", "fix_suggestion": "Вход — не более [3] с."}]
                results.append({"req_id": rid, "status": "DEFECTS" if vs else "OK", "violations": vs})
            data = {"results": results}
        elif name == "_GroupResponse":
            data = {"contradictions": [], "duplicates": []}
            if "[FR-07]" in user and "[FR-18]" in user:
                data["contradictions"] = [{
                    "req_a": "FR-07", "quote_a": "максимальная сумма одного перевода — 500 000 тенге",
                    "req_b": "FR-18", "quote_b": "Максимальная сумма одного перевода составляет 1 000 000 тенге",
                    "explanation": "500 000 против 1 000 000 тенге.", "fix_suggestion": "Оставить одно значение."}]
        elif name == "_TermResponse":
            data = {"concepts": []}
        else:
            data = {"aspects": [{"id": i, "status": "missing" if i == "audit" else "covered", "quotes": [],
                                 "missing_items": ["перечень событий"] if i == "audit" else [], "comment": ""}
                                for i in ASPECT_IDS]}
        return RawResponse(text=json.dumps(data, ensure_ascii=False), model="fake-model-v2",
                           prompt_tokens=10, completion_tokens=5)


@pytest.fixture(scope="module")
def result():
    return pipeline.run(FIX / "sample_requirements.md", SchemaLLM(), provider="fake", model="fake-model")


def test_pipeline_result(result):
    assert len(result.seg.requirements) == 26
    assert any(v.requirement_id == "FR-02" and v.source in {"llm", "rule+llm"} for v in result.req_violations)
    ids = [v.id for v in result.set_violations]
    assert ids and all(i and i.startswith("S-") for i in ids)
    assert result.llm_stats.models_seen == ["fake-model-v2"]
    assert len(result.sha256) == 64 and result.file_size > 0


def test_markdown_sections_and_anchors(result):
    md = report.render_markdown(result)
    for title in ("## 1. Паспорт запуска", "## 2. Методика", "## 3. Таблица разбиения",
                  "## 4. Проверка каждого требования", "## 5. Проверка набора целиком", "## 6. Сводка",
                  "## 7. Заключение"):
        assert title in md
    for r in result.seg.requirements:
        assert f'<a id="{report.anchor(r.report_id)}"></a>' in md
        assert f"[{r.report_id}](#{report.anchor(r.report_id)})" in md
    for v in result.set_violations:
        assert f'<a id="{report.anchor(v.id)}"></a>' in md
    # каждая строка таблицы — одна строка Markdown
    for line in md.splitlines():
        if line.startswith("|"):
            assert line.endswith("|")
    assert "fake-model-v2" in md and "`fake-model`" in md
    assert "❌ Не готово к разработке" in md  # противоречие FR-07↔FR-18


def test_contradiction_linked_and_counted_once(result):
    ctx = report.build_context(result)
    s = ctx["summary"]
    contra = [v for v in s.unique if v.criterion == "противоречие"]
    assert len(contra) == 1 and contra[0].id and set(contra[0].related_requirement_ids) == {"FR-07", "FR-18"}
    views = {v.req.report_id: v for v in ctx["views"]}
    assert views["FR-07"].status == "fail" and views["FR-18"].status == "fail"
    assert views["FR-01"].status == "ok"
    assert s.total == 26 and s.ok + s.with_issues == 26


def test_files_written(result, tmp_path):
    out = report.write(result, tmp_path / "r" / "report.md", html=True)
    assert out.markdown.is_file() and out.json.name == "report.json" and out.html.name == "report.html"
    html = out.html.read_text(encoding="utf-8")
    assert "<table>" in html and 'href="#req-fr-02"' in html and "@media print" in html
    data = json.loads(out.json.read_text(encoding="utf-8"))
    assert data["passport"]["sha256"] == result.sha256
    assert data["summary"]["requirements"] == 26
    assert {"requirement_violations", "set_violations", "completeness", "verdict"} <= set(data)


def _summary(total, with_critical, crit_vs):
    return report.Summary(total=total, ok=total - with_critical, with_issues=with_critical,
                          with_critical=with_critical, unique=crit_vs,
                          by_severity={"critical": sum(v.severity == "critical" for v in crit_vs), "major": 0,
                                       "minor": 0},
                          by_criterion=[], unverifiable=[], contradictory=[], incomplete=[], other_critical=[],
                          linked=0)


def _v(criterion, severity):
    return Violation(requirement_id="FR-01", criterion=criterion, standard_ref="x", severity=severity, quote="q",
                     location="l", explanation="e", fix_suggestion="f", source="llm")


@pytest.mark.parametrize("total, crit_reqs, vs, expected", [
    (10, 1, [_v("противоречие", "critical")], report.VERDICT_NOT_READY),
    (10, 3, [_v("непроверяемость", "critical")], report.VERDICT_NOT_READY),  # 30% > 20%
    (10, 2, [_v("непроверяемость", "critical")], report.VERDICT_WITH_FIXES),  # ровно 20% — не больше
    (10, 0, [_v("неоднозначность", "major")], report.VERDICT_READY),
])
def test_verdict_rule(total, crit_reqs, vs, expected):
    assert report.verdict(_summary(total, crit_reqs, vs)).title == expected


def test_passport_from_cache(result):
    st = result.llm_stats
    saved = (st.models_seen, st.cache_hits)
    try:
        st.models_seen, st.cache_hits = [], 5
        rows = dict(report.passport(result))
        assert rows["Фактическая модель (ответ API)"].startswith("из кэша")
        assert rows["Температура"] == "0"
    finally:
        st.models_seen, st.cache_hits = saved


def test_provider_label():
    assert report.provider_label("openai_compat", "deepseek-chat") == "DeepSeek (OpenAI-совместимый API)"
    assert report.provider_label("openai_compat", "gpt-4o-mini").startswith("OpenAI-совместимый провайдер")
    assert report.provider_label("gemini", "gemini-2.5-flash") == "Google Gemini"


def test_cell_and_link_refs():
    assert report.cell("a | b\nc") == "a \\| b c"
    assert report.link_refs("См. S-04 и FR-05, но не FR-99", {"S-04", "FR-05"}) == \
        "См. [S-04](#s-04) и [FR-05](#req-fr-05), но не FR-99"
    assert report.anchor("FR-02#2") == "req-fr-02-2"


def test_collapse_overlaps():
    a = _v("проектное решение", "major").model_copy(update={"quote": "библиотеки OpenSSL 3.0 на серверах"})
    b = _v("проектное решение", "major").model_copy(update={"quote": "OpenSSL 3.0", "source": "rule"})
    out, n = pipeline.collapse_overlaps([a, b])
    assert n == 1 and len(out) == 1 and out[0].source == "rule+llm" and "серверах" in out[0].quote


# ---------------------------------------------------------------- CLI


def test_cli_missing_file(tmp_path):
    assert cli.main([str(tmp_path / "nope.pdf"), str(tmp_path / "r.md")]) == 1


def test_cli_config_error(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setattr("validator.config.load_dotenv", lambda **_: None)
    assert cli.main([str(FIX / "sample_requirements.md"), str(tmp_path / "r.md"), "--provider", "gemini"]) == 2


def test_cli_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "test-key-not-real")
    monkeypatch.setattr("validator.config.load_dotenv", lambda **_: None)
    monkeypatch.setattr("validator.llm.get_client", lambda settings, **kw: SchemaLLM())
    out = tmp_path / "report.md"
    code = cli.main([str(FIX / "sample_requirements.md"), str(out), "--provider", "openai_compat",
                     "--model", "deepseek-chat", "--html"])
    assert code == 0
    assert out.is_file() and out.with_suffix(".html").is_file() and out.with_suffix(".json").is_file()
    err = capsys.readouterr().err
    assert "[1/6]" in err and "[6/6]" in err and "Вердикт" in err


# ---------------------------------------------------------------- воспроизведение без ключа

ROOT = Path(__file__).resolve().parents[1]


def test_cli_replay_without_key(tmp_path, monkeypatch):
    for var in ("OPENAI_COMPAT_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("validator.config.load_dotenv", lambda **_: None)
    monkeypatch.setattr("validator.llm.openai_compat.OpenAICompatClient._request",
                        lambda *a, **k: pytest.fail("в режиме --replay API вызываться не должен"))
    out = tmp_path / "report.md"
    code = cli.main([str(FIX / "sample_requirements.pdf"), str(out), "--replay", str(ROOT / "replay" / "sample_requirements")])
    assert code == 0
    data = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert data["passport"]["llm"]["calls"] == 0 and data["passport"]["llm"]["cache_hits"] > 0
    assert "из кэша" in out.read_text(encoding="utf-8")


def test_cli_replay_missing_answers(tmp_path):
    folder = tmp_path / "replay"
    folder.mkdir()
    (folder / "replay.json").write_text('{"provider": "openai_compat", "model": "deepseek-chat"}', encoding="utf-8")
    code = cli.main([str(FIX / "sample_requirements.pdf"), str(tmp_path / "r.md"), "--replay", str(folder)])
    assert code == 7


def test_cli_replay_not_a_folder(tmp_path):
    assert cli.main([str(FIX / "sample_requirements.pdf"), str(tmp_path / "r.md"), "--replay", str(tmp_path)]) == 7


def test_replay_folder_has_no_secrets():
    sys_path = str(ROOT / "scripts")
    import sys

    sys.path.insert(0, sys_path)
    from export_replay import scan_secrets

    for folder in (ROOT / "replay").iterdir():
        assert scan_secrets(folder, []) == [], folder
