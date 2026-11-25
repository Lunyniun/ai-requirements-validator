"""Генерирует производные тестовые фикстуры из tests/fixtures/sample_requirements.md:

- sample_no_ids.md         — тот же текст без ID требований (FR-01, NFR-01 ...);
- sample_requirements.pdf  — PDF с кириллицей (Arial из Windows или DejaVu Sans);
- sample_unnumbered_headings.pdf — тот же PDF, но заголовки без номеров (распознавание по шрифту).

Запуск: python scripts/build_fixtures.py
Свой шрифт: переменные FIXTURE_FONT_REGULAR и FIXTURE_FONT_BOLD (пути к .ttf).
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from fpdf import FPDF

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SRC = FIXTURES / "sample_requirements.md"

REQ_ID_RE = re.compile(r"^(\s*-\s+)\*\*(?:FR|NFR)-\d+\.\*\*\s+", re.MULTILINE)
HEADING_NUM_RE = re.compile(r"^(#{1,6}\s+)\d+(?:\.\d+)*\.?\s+", re.MULTILINE)

FONT_CANDIDATES = [
    (Path(r"C:\Windows\Fonts\arial.ttf"), Path(r"C:\Windows\Fonts\arialbd.ttf")),
    (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
     Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
    (Path("/Library/Fonts/Arial Unicode.ttf"), Path("/Library/Fonts/Arial Unicode.ttf")),
]


def strip_ids(md: str) -> str:
    return REQ_ID_RE.sub(r"\1", md)


def find_fonts() -> tuple[Path, Path]:
    env_reg, env_bold = os.getenv("FIXTURE_FONT_REGULAR"), os.getenv("FIXTURE_FONT_BOLD")
    if env_reg:
        return Path(env_reg), Path(env_bold or env_reg)
    for regular, bold in FONT_CANDIDATES:
        if regular.is_file() and bold.is_file():
            return regular, bold
    sys.exit("Не найден TTF-шрифт с кириллицей. Задайте FIXTURE_FONT_REGULAR / FIXTURE_FONT_BOLD.")


class _PDF(FPDF):
    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Body", size=9)
        self.cell(0, 10, f"Стр. {self.page_no()}", align="C")


def md_to_pdf(md: str, out: Path, title: str = "ТЗ: модуль P2P-переводов «Демо Банк Онлайн»") -> int:
    regular, bold = find_fonts()
    pdf = _PDF(format="A4")
    pdf.set_margins(20, 20, 20)
    pdf.set_auto_page_break(True, margin=20)
    pdf.add_font("Body", "", str(regular))
    pdf.add_font("Body", "B", str(bold))
    pdf.set_title(title)
    pdf.set_creation_date(datetime(2026, 11, 10, tzinfo=timezone.utc))  # воспроизводимая сборка
    pdf.add_page()

    def para(text: str, size: float = 11, style: str = "", gap: float = 1.5, indent: float = 0) -> None:
        pdf.set_font("Body", style, size)
        pdf.set_x(pdf.l_margin + indent)
        pdf.multi_cell(0, size * 0.5, text, markdown=True, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(gap)

    for line in md.splitlines():
        s = line.rstrip()
        if not s:
            continue
        if s.startswith("### "):
            pdf.ln(1)
            para(s[4:], size=12, style="B")
        elif s.startswith("## "):
            pdf.ln(3)
            para(s[3:], size=14, style="B", gap=2)
        elif s.startswith("# "):
            para(s[2:], size=18, style="B", gap=3)
        elif s.lstrip().startswith("- "):
            para("•  " + s.lstrip()[2:], indent=4)
        else:
            para(s)

    pdf.output(str(out))
    return pdf.page_no()


def main() -> None:
    md = SRC.read_text(encoding="utf-8")

    no_ids = strip_ids(md)
    (FIXTURES / "sample_no_ids.md").write_text(no_ids, encoding="utf-8", newline="\n")

    pages = md_to_pdf(md, FIXTURES / "sample_requirements.pdf")
    print(f"sample_no_ids.md: удалено ID — {len(REQ_ID_RE.findall(md))}")
    print(f"sample_requirements.pdf: страниц — {pages}")

    # вариант без номеров у заголовков — проверка распознавания заголовков по шрифту
    unnumbered = HEADING_NUM_RE.sub(r"\1", md)
    pages = md_to_pdf(unnumbered, FIXTURES / "sample_unnumbered_headings.pdf")
    print(f"sample_unnumbered_headings.pdf: страниц — {pages}")


if __name__ == "__main__":
    main()
