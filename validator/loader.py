"""Загрузка документа требований: PDF (основной), DOCX, MD, TXT → Document.

PDF: текст постранично; удаляются колонтитулы (повторяющиеся строки у краёв страниц) и номера
страниц; склеиваются переносы слов (в т.ч. через границу страниц). Соответствие
позиция-в-тексте → страница хранится в Document.pages. Заголовки (в т.ч. ненумерованные)
распознаются по шрифту: крупнее основного текста или целиком жирная короткая строка без
точки в конце → Document.heading_hints.
DOCX: заголовки превращаются в markdown-заголовки (#), списки — в «- », таблицы — в строки «a | b».
Таблицы PDF (с линиями сетки) извлекаются pdfplumber и тоже превращаются в строки «a | b» — построчное
извлечение текста перемешивает ячейки соседних колонок.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .models import Document, HeadingHint, Page

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".md", ".txt")

# (текст строки, номер страницы, уровень заголовка по шрифту или None)
Line = tuple[str, int, Optional[int]]

_PAGE_NUM_RE = re.compile(
    r"^\s*[-–—]?\s*(?:(?:стр\.?|страница|page|p\.)\s*)?\d{1,4}"
    r"\s*(?:(?:из|of|/)\s*\d{1,4})?\s*[-–—]?\s*$",
    re.IGNORECASE,
)
_EDGE_LINES = 2  # сколько строк сверху/снизу страницы считаются зоной колонтитулов

_HYPHEN_END_RE = re.compile(r"(\S*?)([A-Za-zА-Яа-яЁё])-$")
_LOWER_START_RE = re.compile(r"^([a-zа-яё][\w]*)")
_HYPHENATED_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+-[A-Za-zА-Яа-яЁё0-9]+")

# заголовок по шрифту
_HEADING_SIZE_RATIO = 1.15  # крупнее основного текста на 15%+
_HEADING_BOLD_SHARE = 0.9  # доля жирных символов в строке
_HEADING_MAX_CHARS = 120
_HEADING_MAX_WORDS = 12
_NUMBERED_START_RE = re.compile(r"^\d{1,2}(?:\.\d{1,3})*\.?\s")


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
        raw = _load_docx(path)
    else:
        raw = _read_text(path).splitlines()
    return _build(path, ext[1:], [(ln, 1, None) for ln in raw], 1, has_pages=False)


# ---------------------------------------------------------------- сборка


def _build(path: Path, fmt: str, lines: list[Line], n_pages: int, has_pages: bool) -> Document:
    parts: list[str] = []
    page_starts: dict[int, int] = {}
    hints: list[HeadingHint] = []
    offset = 0
    for text, page, level in lines:
        page_starts.setdefault(page, offset)
        if level is not None:
            hints.append(HeadingHint(start=offset, level=level))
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
        name=path.name,
        path=str(path),
        format=fmt,
        text=full,
        pages=pages,
        has_pages=has_pages,
        heading_hints=hints,
    )


# ---------------------------------------------------------------- PDF


@dataclass
class _PdfLine:
    text: str
    size: float  # медианный кегль непробельных символов
    bold: float  # доля жирных символов
    n_chars: int


def _cell_text(cell: Optional[str]) -> str:
    text = re.sub(r"(?<=[A-Za-zА-Яа-яЁё])-\n(?=[a-zа-яё])", "", cell or "")  # перенос внутри ячейки
    return re.sub(r"\s+", " ", text).replace("|", "/").strip()


def _pdf_tables(page) -> list[tuple[tuple[float, float, float, float], list[str]]]:
    """Таблицы страницы: (bbox, строки «a | b | c»). Таблицы из одной колонки или строки — не таблицы."""
    out = []
    try:
        tables = page.find_tables()
    except Exception:  # noqa: BLE001 — нестандартная разметка страницы не должна ронять загрузку
        return out
    for t in tables:
        rows = [[_cell_text(c) for c in row] for row in t.extract()]
        rows = [r for r in rows if any(r)]
        if len(rows) < 2 or max(len(r) for r in rows) < 2:
            continue
        out.append((t.bbox, [" | ".join(r) for r in rows]))
    return out


def _pdf_page_lines(page) -> list[_PdfLine]:
    tables = _pdf_tables(page)

    def in_table(ln: dict) -> Optional[int]:
        cy = (ln["top"] + ln["bottom"]) / 2
        for i, ((x0, top, x1, bottom), _) in enumerate(tables):
            if top <= cy <= bottom and ln["x0"] < x1 and ln["x1"] > x0:
                return i
        return None

    out: list[_PdfLine] = []
    emitted: set[int] = set()
    for ln in page.extract_text_lines(return_chars=True, strip=True):
        ti = in_table(ln) if tables else None
        if ti is not None:
            if ti not in emitted:  # таблица целиком — на месте её первой строки
                emitted.add(ti)
                out.extend(_PdfLine(row, 0.0, 0.0, 0) for row in tables[ti][1])
            continue
        chars = [c for c in ln["chars"] if c["text"].strip()]
        if not chars:
            out.append(_PdfLine(ln["text"], 0.0, 0.0, 0))
            continue
        size = statistics.median(float(c["size"]) for c in chars)
        bold = sum("bold" in str(c.get("fontname", "")).lower() for c in chars) / len(chars)
        out.append(_PdfLine(ln["text"], round(size, 1), bold, len(chars)))
    return out


def _body_size(pages: list[list[_PdfLine]]) -> float:
    """Основной кегль документа — самый частый по числу символов."""
    weights: Counter[float] = Counter()
    for page in pages:
        for ln in page:
            if ln.n_chars:
                weights[ln.size] += ln.n_chars
    return weights.most_common(1)[0][0] if weights else 0.0


def is_heading_line(text: str, size: float, bold: float, body: float) -> bool:
    t = text.strip()
    if not t or len(t) > _HEADING_MAX_CHARS or len(t.split()) > _HEADING_MAX_WORDS:
        return False
    if t.endswith((".", ",", ";", ":")) or not (t[0].isupper() or t[0].isdigit() or t[0] in "«\""):
        return False
    if body <= 0:
        return False
    bigger = size >= body * _HEADING_SIZE_RATIO
    bold_line = bold >= _HEADING_BOLD_SHARE and size >= body * 0.95
    return bigger or bold_line


def _load_pdf(path: Path) -> tuple[list[Line], int]:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        raw_pages = [_pdf_page_lines(p) for p in pdf.pages]

    body = _body_size(raw_pages)
    masks = header_footer_mask([[ln.text for ln in page] for page in raw_pages])

    # (text, page, size заголовка или None)
    kept: list[tuple[str, int, Optional[float]]] = []
    for page_no, (page, mask) in enumerate(zip(raw_pages, masks), start=1):
        for ln, keep in zip(page, mask):
            if keep:
                hsize = ln.size if is_heading_line(ln.text, ln.size, ln.bold, body) else None
                kept.append((ln.text.rstrip(), page_no, hsize))
    kept = _merge_wrapped_headings(kept)

    # уровень: 1 — самый крупный кегль среди заголовков
    sizes = sorted({s for _, _, s in kept if s is not None}, reverse=True)
    level_of = {s: i + 1 for i, s in enumerate(sizes)}
    lines: list[Line] = [(t, p, level_of[s] if s is not None else None) for t, p, s in kept]

    vocab = {w.lower() for w in _HYPHENATED_WORD_RE.findall("\n".join(t for t, _, _ in lines))}
    return glue_hyphens(lines, vocab), len(raw_pages)


def _merge_wrapped_headings(
    lines: list[tuple[str, int, Optional[float]]],
) -> list[tuple[str, int, Optional[float]]]:
    """Заголовок, перенесённый на 2 строки (тот же кегль, та же страница), склеивается в одну."""
    out: list[tuple[str, int, Optional[float]]] = []
    for text, page, size in lines:
        if (
            out
            and size is not None
            and out[-1][2] == size
            and out[-1][1] == page
            and not _NUMBERED_START_RE.match(text)
        ):
            out[-1] = (out[-1][0] + " " + text.strip(), page, size)
            continue
        out.append((text, page, size))
    return out


def _header_key(line: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", line.strip().lower()))


def header_footer_mask(pages: list[list[str]]) -> list[list[bool]]:
    """True — строку оставить. Удаляются номера страниц и строки, повторяющиеся у краёв
    большинства страниц (только в зоне _EDGE_LINES сверху/снизу)."""
    n = len(pages)
    counts: Counter[str] = Counter()
    for lines in pages:
        nonempty = [ln for ln in lines if ln.strip()]
        edge = nonempty[:_EDGE_LINES] + nonempty[-_EDGE_LINES:]
        counts.update({_header_key(ln) for ln in edge})
    threshold = max(2, math.ceil(0.6 * n))
    repeated = {k for k, c in counts.items() if c >= threshold} if n >= 3 else set()

    masks: list[list[bool]] = []
    for lines in pages:
        nonempty_idx = [i for i, ln in enumerate(lines) if ln.strip()]
        edge_idx = set(nonempty_idx[:_EDGE_LINES] + nonempty_idx[-_EDGE_LINES:])
        masks.append(
            [
                not (i in edge_idx and (_PAGE_NUM_RE.match(ln) or _header_key(ln) in repeated))
                for i, ln in enumerate(lines)
            ]
        )
    return masks


def strip_headers_footers(pages: list[list[str]]) -> list[list[str]]:
    masks = header_footer_mask(pages)
    return [[ln for ln, keep in zip(lines, mask) if keep] for lines, mask in zip(pages, masks)]


def glue_hyphens(lines: list[tuple], vocab: set[str]) -> list[tuple]:
    """Склеивает перенос «сло-\\nво» → «слово». Дефис сохраняется, если слово с дефисом
    встречается в документе (push-уведомление) или левая часть содержит цифры/заглавные (P2P-).
    Элементы — кортежи (text, page, ...); при склейке остальные поля берутся у первой строки."""
    out: list[tuple] = []
    for item in lines:
        text = item[0]
        if out:
            prev = out[-1][0]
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
                out[-1] = (joined, *out[-1][1:])
                continue
        out.append(tuple(item))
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
