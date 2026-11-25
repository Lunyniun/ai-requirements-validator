"""Тесты сегментатора на фикстурах. LLM-тест использует реальный API (с кэшем) и
пропускается, если ключ не настроен."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from validator.config import ConfigError, load_settings
from validator.loader import load_document
from validator.quote_verify import normalize
from validator.segmenter import segment

FIX = Path(__file__).parent / "fixtures"

EXPECTED_IDS = [f"FR-{i:02d}" for i in range(1, 20)] + [f"NFR-{i:02d}" for i in range(1, 8)]
SECTIONS = {
    **{f"FR-{i:02d}": "3.1 Регистрация и аутентификация" for i in range(1, 6)},
    **{f"FR-{i:02d}": "3.2 Переводы" for i in range(6, 14)},
    **{f"FR-{i:02d}": "3.3 Уведомления и история операций" for i in range(14, 18)},
    **{f"FR-{i:02d}": "3.4 Лимиты и безопасность операций" for i in range(18, 20)},
    "NFR-01": "4.1 Производительность",
    "NFR-02": "4.1 Производительность",
    "NFR-03": "4.2 Надёжность",
    "NFR-04": "4.3 Безопасность",
    "NFR-05": "4.3 Безопасность",
    "NFR-06": "4.4 Удобство использования и совместимость",
    "NFR-07": "4.4 Удобство использования и совместимость",
}
# страница начала требования в PDF: FR-16 начинается на стр. 2 и продолжается на стр. 3
PDF_PAGES = {rid: (2 if i < 16 else 3) for i, rid in enumerate(EXPECTED_IDS)}

MD_TEXTS = {
    m.group(1): re.sub(r"\s+", " ", m.group(2)).strip()
    for m in re.finditer(
        r"^- \*\*((?:FR|NFR)-\d+)\.\*\* (.+)$",
        (FIX / "sample_requirements.md").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
}


def _check_regex_result(seg, pdf: bool) -> None:
    assert seg.method == "regex"
    assert [r.doc_id for r in seg.requirements] == EXPECTED_IDS
    assert [r.report_id for r in seg.requirements] == EXPECTED_IDS
    for r in seg.requirements:
        assert r.section == SECTIONS[r.doc_id], r.doc_id
        assert normalize(r.text) == normalize(MD_TEXTS[r.doc_id]), r.doc_id
        if pdf:
            assert r.page == PDF_PAGES[r.doc_id], r.doc_id
        else:
            assert r.page is None


def test_md_regex():
    seg = segment(load_document(FIX / "sample_requirements.md"))
    _check_regex_result(seg, pdf=False)


def test_pdf_regex():
    doc = load_document(FIX / "sample_requirements.pdf")
    seg = segment(doc)
    _check_regex_result(seg, pdf=True)
    assert "Стр." not in doc.text  # колонтитулы удалены
    # позиции требований указывают на их текст
    for r in seg.requirements:
        assert r.doc_id in doc.text[r.start : r.end]


def test_sections_list_pdf():
    seg = segment(load_document(FIX / "sample_requirements.pdf"))
    labels = [s.label for s in seg.sections]
    # ненумерованные заголовки титульной части распознаны по шрифту
    assert labels[:4] == [
        "Техническое задание",
        "Модуль P2P-переводов мобильного приложения «Демо Банк Онлайн»",
        "1 Введение",
        "1.1 Назначение документа",
    ]
    assert "4.2 Надёжность" in labels and labels[-1] == "5 Приёмка"
    s = next(s for s in seg.sections if s.number == "4.2")
    assert s.heading == "4.2 Надёжность" and s.page == 3 and s.level == 2
    assert next(s for s in seg.sections if s.number == "1").heading == "1. Введение"


def test_pdf_unnumbered_headings_by_font():
    md = (FIX / "sample_requirements.md").read_text(encoding="utf-8")
    md_headings = [
        (len(m.group(1)), re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", m.group(2)))
        for m in re.finditer(r"^(#{1,6})\s+(.+)$", md, re.MULTILINE)
    ]
    seg = segment(load_document(FIX / "sample_unnumbered_headings.pdf"))
    # ровно те же заголовки, с теми же уровнями, без ложных разделов из основного текста
    assert [(s.level, s.title) for s in seg.sections] == md_headings
    assert all(s.number == "" for s in seg.sections)
    by_id = {r.doc_id: r for r in seg.requirements}
    assert len(by_id) == 26
    assert by_id["FR-01"].section == "Регистрация и аутентификация"
    assert by_id["NFR-03"].section == "Надёжность" and by_id["NFR-03"].page == 3


def test_no_ids_without_llm_falls_back_to_modal():
    seg = segment(load_document(FIX / "sample_no_ids.md"), llm=None)
    assert seg.method == "modal"
    assert seg.warnings
    # требования без «должен» (FR-07, FR-10, FR-18) этим способом не находятся — поэтому нужна LLM
    assert 20 <= len(seg.requirements) < 26


def _llm_or_skip():
    try:
        settings = load_settings()
    except ConfigError:
        pytest.skip("LLM-ключ не настроен")
    from validator.llm import get_client

    return get_client(settings)


@pytest.mark.llm
def test_no_ids_llm():
    llm = _llm_or_skip()
    seg = segment(load_document(FIX / "sample_no_ids.md"), llm=llm)
    assert seg.method == "llm"
    assert [r.report_id for r in seg.requirements] == [f"R-{i:03d}" for i in range(1, 27)]
    assert all(r.doc_id == "—" for r in seg.requirements)
    for r, rid in zip(seg.requirements, EXPECTED_IDS):
        assert normalize(r.text) == normalize(MD_TEXTS[rid]), (r.report_id, rid)
        assert r.section == SECTIONS[rid]


def test_composite_ids(tmp_path):
    md = ("# ТЗ\n\n## 2. Требования\n\n"
          "- **P2P-FR-01.** Система должна A.\n- **B2C-NFR-03.** Система должна B.\n"
          "- **SYS.FR-1.2** Система должна C.\n- AES-256 — алгоритм шифрования.\n")
    path = tmp_path / "c.md"
    path.write_text(md, encoding="utf-8")
    seg = segment(load_document(path))
    assert [r.doc_id for r in seg.requirements] == ["P2P-FR-01", "B2C-NFR-03", "SYS.FR-1.2"]


def test_pdf_wrapped_numbered_item_is_not_heading():
    doc = load_document(FIX / "holdout" / "holdout_noid.pdf")
    seg = segment(doc)
    titles = [s.title for s in seg.sections]
    assert "Начисление кешбэка" in titles and "Подключение к программе" in titles
    assert not any(t.startswith(("Максимальный", "Партнёры")) for t in titles)
