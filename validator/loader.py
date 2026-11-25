"""Загрузка документа требований: PDF (основной), DOCX, MD, TXT → Document.

PDF: текст постранично; удаляются колонтитулы (повторяющиеся строки у краёв страниц) и номера
страниц; склеиваются переносы слов (в т.ч. через границу страниц). Соответствие
позиция-в-тексте → страница хранится в Document.pages.
DOCX: заголовки превращаются в markdown-заголовки (#), списки — в «- », таблицы — в строки «a | b».
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

from .models import Document, Page

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".md", ".txt")

# (текст строки, номер страницы)
Line = tuple[str, int]

_PAGE_NUM_RE = re.compile(
    r"^\s*[-–—]?\s*(?:(?:стр\.?|страница|page|p\.)\s*)?\d{1,4}"
    r"\s*(?:(?:из|of|/)\s*\d{1,4})?\s*[-–—]?\s*$",
    re.IGNORECASE,
)
_EDGE_LINES = 2  # сколько строк сверху/снизу страницы считаются зоной колонтитулов

_HYPHEN_END_RE = re.compile(r"(\S*?)([A-Za-zА-Яа-яЁё])-$")
_LOWER_START_RE = re.compile(r"^([a-zа-яё][\w]*)")
_HYPHENATED_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+-[A-Za-zА-Яа-яЁё0-9]+")


def load_document(path: Path | str) -> Document:
    """Возвращает Document с полным текстом и разбиением по страницам."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"Неподдерживаемый формат '{ext}'. Поддерживаются: {', '.join(SUPPORTED_EXTENSIONS)}"
        )
    if not path.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")

    if ext == ".pdf":
        lines, n_pages = _load_pdf(path)
        return _build(path, "pdf", lines, n_pages, has_pages=True)
    if ext == ".docx":
        lines = [(line, 1) for line in _load_docx(path)]
    else:
        lines = [(line, 1) for line in _read_text(path).splitlines()]
    return _build(path, ext[1:], lines, 1, has_pages=False)


# ---------------------------------------------------------------- сборка


def _build(path: Path, fmt: str, lines: list[Line], n_pages: int, has_pages: bool) -> Document:
    parts: list[str] = []
    page_starts: dict[int, int] = {}
    offset = 0
    for text, page in lines:
        page_starts.setdefault(page, offset)
        parts.append(text)
        offset += len(text) + 1
    full = "\n".join(parts)

    pages: list[Page] = []
    prev_end = 0
    for number in range(1, n_pages + 1):
        start = page_starts.get(number, prev_end)
        pages.append(Page(number=number, start=start, end=start))
        prev_end = start
    for i, p in enumerate(pages):
        p.end = pages[i + 1].start if i + 1 < len(pages) else len(full)

    return Document(
        name=path.name, path=str(path), format=fmt, text=full, pages=pages, has_pages=has_pages
    )


# ---------------------------------------------------------------- PDF


def _load_pdf(path: Path) -> tuple[list[Line], int]:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        raw_pages = [(page.extract_text() or "").splitlines() for page in pdf.pages]
    cleaned = strip_headers_footers(raw_pages)
    lines = [(ln.rstrip(), i + 1) for i, page in enumerate(cleaned) for ln in page]
    vocab = {w.lower() for w in _HYPHENATED_WORD_RE.findall("\n".join(t for t, _ in lines))}
    return glue_hyphens(lines, vocab), len(raw_pages)


def _header_key(line: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", line.strip().lower()))


def strip_headers_footers(pages: list[list[str]]) -> list[list[str]]:
    """Удаляет номера страниц и строки, повторяющиеся у краёв большинства страниц."""
    n = len(pages)
    counts: Counter[str] = Counter()
    for lines in pages:
        nonempty = [ln for ln in lines if ln.strip()]
        edge = nonempty[:_EDGE_LINES] + nonempty[-_EDGE_LINES:]
        counts.update({_header_key(ln) for ln in edge})
    threshold = max(2, math.ceil(0.6 * n))
    repeated = {k for k, c in counts.items() if n >= 3 and c >= threshold} if n >= 3 else set()

    result: list[list[str]] = []
    for lines in pages:
        nonempty_idx = [i for i, ln in enumerate(lines) if ln.strip()]
        edge_idx = set(nonempty_idx[:_EDGE_LINES] + nonempty_idx[-_EDGE_LINES:])
        result.append(
            [
                ln
                for i, ln in enumerate(lines)
                if not (i in edge_idx and (_PAGE_NUM_RE.match(ln) or _header_key(ln) in repeated))
            ]
        )
    return result


def glue_hyphens(lines: list[Line], vocab: set[str]) -> list[Line]:
    """Склеивает перенос «сло-\\nво» → «слово». Дефис сохраняется, если слово с дефисом
    встречается в документе (push-уведомление) или левая часть содержит цифры/заглавные (P2P-)."""
    out: list[Line] = []
    for text, page in lines:
        if out:
            prev, prev_page = out[-1]
            m_end = _HYPHEN_END_RE.search(prev.rstrip())
            m_start = _LOWER_START_RE.match(text.lstrip())
            if m_end and m_start and not prev.rstrip().endswith(" -"):
                left = m_end.group(1) + m_end.group(2)  # последнее «слово» строки без дефиса
                right = m_start.group(1)
                keep = (
                    f"{left}-{right}".lower() in vocab
                    or any(ch.isdigit() or ch.isupper() for ch in left)
                )
                base = prev.rstrip()
                joined = (base if keep else base[:-1]) + text.lstrip()
                out[-1] = (joined, prev_page)
                continue
        out.append((text, page))
    return out


# ---------------------------------------------------------------- DOCX


def _load_docx(path: Path) -> list[str]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(str(path))
    lines: list[str] = []
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            lines.append(_docx_paragraph(Paragraph(child, d)))
        elif tag == "tbl":
            table = Table(child, d)
            for row in table.rows:
                cells: list[str] = []
                seen: set[int] = set()
                for cell in row.cells:  # объединённые ячейки повторяются
                    if id(cell._tc) in seen:
                        continue
                    seen.add(id(cell._tc))
                    cells.append(re.sub(r"\s+", " ", cell.text).strip())
                lines.append(" | ".join(cells))
            lines.append("")
    return lines


def _docx_paragraph(p) -> str:
    text = p.text.strip()
    if not text:
        return ""
    style = (p.style.name if p.style is not None else "") or ""
    m = re.match(r"(?:Heading|Заголовок)\s*(\d)", style, re.IGNORECASE)
    if m or style.lower() == "title":
        level = int(m.group(1)) if m else 1
        return "#" * min(level, 6) + " " + text
    if "list" in style.lower() or "спис" in style.lower():
        return "- " + text
    return text


# ---------------------------------------------------------------- MD / TXT


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")
