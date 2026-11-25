"""Тесты загрузчика: колонтитулы, переносы, DOCX, кодировки, quote_verify.locate."""

from __future__ import annotations

from pathlib import Path

import pytest

from validator.loader import glue_hyphens, load_document, strip_headers_footers
from validator.quote_verify import locate

FIX = Path(__file__).parent / "fixtures"


def test_strip_headers_footers():
    bodies = [[f"абзац {c}{k}" for k in "абвгд"] for c in "ЖЗИК"]
    pages = [["ООО Пример. ТЗ v1", *body, f"- {i} -"] for i, body in enumerate(bodies, start=1)]
    out = strip_headers_footers(pages)
    assert out == bodies


def test_strip_keeps_body_lines_with_numbers():
    pages = [["Заголовок", "42", "конец"], ["Другое", "текст", "Стр. 2 из 3"]]
    out = strip_headers_footers(pages)
    assert out[0] == ["Заголовок", "конец"]  # «42» у края — номер страницы
    assert out[1] == ["Другое", "текст"]


def test_glue_hyphens():
    lines = [("Система должна обеспечи-", 1), ("вать перевод и push-", 1), ("уведомление", 2), ("P2P-", 2), ("переводы", 2)]
    out = glue_hyphens(lines, vocab={"push-уведомление"})
    assert out == [("Система должна обеспечивать перевод и push-уведомление", 1), ("P2P-переводы", 2)]


def test_pdf_pages_and_offsets():
    doc = load_document(FIX / "sample_requirements.pdf")
    assert doc.has_pages and [p.number for p in doc.pages] == [1, 2, 3]
    pos = doc.text.index("FR-01.")
    assert doc.page_at(pos) == 2
    assert doc.page_at(doc.text.index("NFR-07.")) == 3
    assert doc.page_at(0) == 1


def test_md_txt_encodings(tmp_path):
    p = tmp_path / "t.txt"
    p.write_bytes("Система должна работать.".encode("cp1251"))
    doc = load_document(p)
    assert doc.text == "Система должна работать." and not doc.has_pages and doc.page_at(0) is None


def test_docx(tmp_path):
    import docx

    d = docx.Document()
    d.add_heading("3.1 Переводы", level=2)
    d.add_paragraph("FR-01. Система должна выполнять перевод.")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text = "FR-02"
    t.rows[0].cells[1].text = "Система должна показывать комиссию."
    path = tmp_path / "t.docx"
    d.save(path)

    doc = load_document(path)
    assert "## 3.1 Переводы" in doc.text
    assert "FR-02 | Система должна показывать комиссию." in doc.text


def test_unsupported(tmp_path):
    p = tmp_path / "x.rtf"
    p.write_text("x")
    with pytest.raises(ValueError):
        load_document(p)


def test_locate():
    text = "Первая строка.\nСистема  должна\nработать «быстро» — всегда.\n"
    span = locate('система должна работать "быстро" - всегда', text)
    assert span is not None and text[span[0] : span[1]].startswith("Система")
    assert text[span[0] : span[1]].endswith("всегда")
    assert locate("совсем другой текст которого нет", text) is None
    # нечёткое совпадение (опечатка)
    assert locate("Система должна работать «бысто» — всегда", text) is not None
