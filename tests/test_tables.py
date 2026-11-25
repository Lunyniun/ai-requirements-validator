"""Таблицы требований: DOCX, Markdown, PDF — строка таблицы = требование, ID и атрибуты из колонок."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from validator import checks_set
from validator.loader import load_document
from validator.segmenter import segment

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).parent / "fixtures"
ROWS = [
    ("ТР-1", "Система должна принимать заявку через мобильное приложение банка.", "Высокий"),
    ("ТР-2", "Решение по заявке должно приниматься не позднее 5 минут после подачи.", "Высокий"),
    ("ТР-3", "Система должна отправлять клиенту SMS с решением по заявке.", "Средний"),
]


def _check(seg, ids=("ТР-1", "ТР-2", "ТР-3")):
    assert seg.method == "table"
    assert [r.doc_id for r in seg.requirements] == list(ids)
    assert seg.requirements[1].text == ROWS[1][1]
    assert seg.requirements[0].attributes.get("Приоритет") == "Высокий"


def test_docx_table_holdout():
    doc = load_document(FIX / "holdout" / "holdout_table.docx")
    seg = segment(doc)
    assert seg.method == "table" and len(seg.requirements) == 22
    assert [r.doc_id for r in seg.requirements[:3]] == ["1", "2", "3"]
    r5 = seg.requirements[4]
    assert r5.text == "Решение по Заявке должно приниматься оперативно."
    assert doc.text[r5.start:r5.end] == r5.text  # позиция — ровно ячейка требования
    assert r5.section == "2 Функциональные требования" and r5.attributes["Приоритет"] == "Высокий"
    assert checks_set.check_ranking(doc, seg) == []  # колонка «Приоритет» есть
    assert checks_set.check_traceability(doc, seg) == []  # ID из колонки «№»


def test_markdown_table(tmp_path):
    md = "# ТЗ\n\n## 2. Требования\n\n| ID | Требование | Приоритет |\n|---|---|---|\n" + \
        "\n".join(f"| {i} | {t} | {p} |" for i, t, p in ROWS) + "\n"
    path = tmp_path / "t.md"
    path.write_text(md, encoding="utf-8")
    _check(segment(load_document(path)))


def test_table_without_requirement_column_is_ignored(tmp_path):
    md = "# ТЗ\n\n| Параметр | Значение |\n|---|---|\n| Лимит | 100 |\n| Срок | 5 дней |\n\n" \
         "- FR-01. Система должна A.\n- FR-02. Система должна B.\n- FR-03. Система должна C.\n"
    path = tmp_path / "t.md"
    path.write_text(md, encoding="utf-8")
    seg = segment(load_document(path))
    assert seg.method == "regex" and [r.doc_id for r in seg.requirements] == ["FR-01", "FR-02", "FR-03"]


def test_pdf_table(tmp_path):
    fpdf = pytest.importorskip("fpdf")
    sys.path.insert(0, str(ROOT / "scripts"))
    from build_fixtures import find_fonts

    regular, bold = find_fonts()
    pdf = fpdf.FPDF()
    pdf.add_font("Body", "", str(regular))
    pdf.add_font("Body", "B", str(bold))
    pdf.add_page()
    pdf.set_font("Body", "B", 16)
    pdf.cell(0, 10, "2. Требования к сервису", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Body", "", 11)
    with pdf.table(col_widths=(20, 120, 30)) as table:
        for row in [("№", "Требование", "Приоритет"), *ROWS]:
            r = table.row()
            for c in row:
                r.cell(c)
    path = tmp_path / "t.pdf"
    pdf.output(str(path))
    doc = load_document(path)
    seg = segment(doc)
    _check(seg)
    assert seg.requirements[0].section == "2 Требования к сервису"
