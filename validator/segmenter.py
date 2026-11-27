"""Разбиение документа на отдельные требования + список разделов.

1. Regex: строки с ID (FR-01, REQ-001, NFR-1, ТТ-3, УТ-1) или с многоуровневой нумерацией
   (3.2.1) и модальным глаголом. Многострочные требования собираются до следующего ID,
   заголовка, пункта списка или пустой строки (в PDF пустых строк нет).
2. Смешанный режим (есть ID, но ≥ MIXED_MIN_TOTAL символов текста в разделах без ID — нефункциональные,
   интеграция, спецификация API, таблицы параметров, критерии приёмки): эти разделы размечает LLM, R-xxx.
3. Если требований с явными ID меньше MIN_REGEX_REQS — LLM-сегментация: модель возвращает
   дословные цитаты, каждая ищется в тексте (quote_verify.locate); ненайденные отбрасываются.
   Без LLM — запасной вариант: абзацы/пункты с формулировками «должен/может/shall/must».
4. Требованиям без ID документа присваиваются R-001, R-002…, doc_id = «—».

Таблицы требований (строки «a | b | c» из DOCX/PDF или Markdown-таблицы): если в заголовке таблицы есть
колонка требования («Требование», «Описание», «Requirement»…), каждая строка — одно требование;
ID берётся из колонки «№»/«ID», прочие колонки («Приоритет», «Источник»…) — в Requirement.attributes.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from .llm.base import LLMClient
from .models import NO_DOC_ID, Document, Requirement, Section, SegmentationResult
from .quote_verify import locate

MIN_REGEX_REQS = 3
LLM_CHUNK_CHARS = 6000
PROMPTS_DIR = Path(__file__).parent / "prompts"

# ---------------------------------------------------------------- регулярные выражения

# ID требования: FR-01, REQ-001, ТТ-3, а также составные префиксы P2P-FR-01, B2C-NFR-03, SYS.FR-1.2
ID_CORE = r"[A-ZА-ЯЁ][A-ZА-ЯЁ0-9]{0,7}(?:[-_.][A-ZА-ЯЁ][A-ZА-ЯЁ0-9]{0,7}){0,2}[-_]\d{1,4}(?:\.\d{1,3})*"
_ID_CORE = ID_CORE
_ID_LINE_RE = re.compile(
    rf"^\s*\|?\s*(?:[-*•▪◦–]\s+)?(?:\*\*|__)?\[?(?P<id>{_ID_CORE})\]?(?:\*\*|__)?[.:)]?(?:\*\*|__)?"
    rf"\s*(?:[-–—:|]\s*)?(?P<rest>\S.*)$"
)
# префиксы, похожие на ID, но обозначающие стандарты/алгоритмы
_ID_BLACKLIST = {"ISO", "IEC", "IEEE", "AES", "SHA", "RSA", "UTF", "RFC", "TLS", "SSL", "HTTP", "ГОСТ", "СТ", "E"}

_NUM_REQ_RE = re.compile(r"^\s*(?P<num>\d{1,2}(?:\.\d{1,3}){1,4})\.?\s+(?P<rest>\S.*)$")
_MD_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.+?)\s*#*\s*$")
_NUMBERED_TITLE_RE = re.compile(r"^(?P<num>\d{1,2}(?:\.\d{1,3}){0,4})\.?\s+(?P<title>\S.*)$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•▪◦–]|\d{1,2}[.)])\s+")

# таблицы требований: заголовки колонок (сравнение без регистра, ё=е)
_TABLE_REQ_COL_RE = re.compile(
    r"требовани|формулировк|описани|содержани|requirement|description|statement|^текст|^text$"
)
_TABLE_ID_COL_RE = re.compile(
    r"^(?:№|#|n|no\.?|nr\.?|id|ид|идентификатор\w*|номер|код|№\s*п/?п|п/?п|ref\.?|req\.?\s*id|номер требования)$"
)
_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
# таблица параметров API/полей (Parameter | Format | Mandatory | Description | DB field) — не таблица требований:
# «Description» в ней — описание поля; строки уходят в смешанный режим как текст
_PARAM_COL_RE = re.compile(
    r"^(?:parameter|param|параметр\w*|поле|field|name|имя|format|формат|type|тип|size|размер|длина|length"
    r"|mandatory|required|обязательн\w*|db field|поле бд|logic|логика|default|по умолчанию)$"
)
_WEAK_REQ_COL_RE = re.compile(r"^(?:description|описание)$")

# разделы без ID, которые смешанный режим не отправляет в LLM (служебные, не требования)
_SKIP_SECTION_RE = re.compile(
    r"глоссари|термин|определени|сокращени|аббревиатур|назначение документа|область (?:применени|действи)"
    r"|введени|нормативн\w* ссылк|ссылки|аудитори|допущени|история изменени|ревью|согласующ|согласовани"
    r"|содержани|оглавлени|glossary|definition|abbreviation|acronym|introduction|purpose|scope|references"
    r"|audience|assumption|revision|approval|table of contents"
)
MIXED_MIN_CHARS = 40  # раздел без ID короче — не отправляем (подпись, «заполняются тестировщиками»)
MIXED_MIN_TOTAL = 500  # смешанный режим — только если текста без ID набралось не меньше


def _fold(s: str) -> str:
    return s.lower().replace("ё", "е").strip(" *_.:")


def _table_cells(line: str) -> list[str]:
    t = line.strip()
    if t.startswith("|") and t.endswith("|") and len(t) > 1:
        t = t[1:-1]
    return [c.strip() for c in t.split("|")]


def _is_table_line(line: str) -> bool:
    return " | " in line or (line.strip().startswith("|") and line.strip().count("|") >= 2)


_MODAL_RE = re.compile(
    r"\b(?:долж(?:ен|на|но|ны)|обязан\w*|может|могут|shall|must|should)\b", re.IGNORECASE
)


def _clean(text: str) -> str:
    text = text.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip()


def _is_modal(text: str) -> bool:
    return bool(_MODAL_RE.search(text))


def _heading(line: str, fmt: str, hint_level: Optional[int] = None,
             font_headings: bool = False) -> Optional[tuple[str, str, int]]:
    """(номер, заголовок, уровень) или None. hint_level — уровень по шрифту (PDF).
    font_headings=True — заголовки документа распознаны по шрифту: строка без такой пометки заголовком не
    считается (иначе пункт нумерованного списка, перенесённый на следующую строку, похож на заголовок)."""
    if hint_level is not None:
        title = _clean(line)
        if not _is_modal(title):
            n = _NUMBERED_TITLE_RE.match(title)
            if n:
                num = n.group("num")
                return num, n.group("title"), num.count(".") + 1
            return "", title, hint_level
    m = _MD_HEADING_RE.match(line)
    if m:
        title = _clean(m.group("title"))
        n = _NUMBERED_TITLE_RE.match(title)
        if n and not _is_modal(n.group("title")):
            num = n.group("num")
            return num, n.group("title"), num.count(".") + 1
        return "", title, len(m.group("hashes"))
    if fmt == "md" or font_headings:
        return None  # в markdown заголовки — только через #; в PDF с размеченными шрифтами — только по шрифту
    n = _NUMBERED_TITLE_RE.match(line.strip())
    if not n:
        return None
    title = n.group("title").strip()
    if (
        len(line) > 120
        or len(title.split()) > 12
        or not (title[0].isupper() or title[0] in "«\"")
        or title.endswith((".", ",", ";", ":"))
        or _is_modal(title)
        or int(n.group("num").split(".")[0]) > 30
    ):
        return None
    num = n.group("num")
    return num, title, num.count(".") + 1


def _id_line(line: str) -> Optional[tuple[str, str]]:
    m = _ID_LINE_RE.match(line)
    if not m:
        return None
    doc_id = m.group("id")
    if re.split(r"[-_]", doc_id)[0] in _ID_BLACKLIST:
        return None
    return doc_id, m.group("rest").lstrip("| ")


def _num_req(line: str) -> Optional[tuple[str, str]]:
    m = _NUM_REQ_RE.match(line)
    if m and _is_modal(m.group("rest")):
        return m.group("num"), m.group("rest")
    return None


# ---------------------------------------------------------------- проход по строкам


@dataclass
class _Block:
    start: int
    end: int
    lines: list[str] = field(default_factory=list)
    doc_id: Optional[str] = None  # None — блок без ID (кандидат для modal-режима)
    table: bool = False  # строка таблицы требований (требование заведомо)
    attributes: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return _clean(" ".join(self.lines))


def _scan(doc: Document) -> tuple[list[Section], list[_Block], list[_Block]]:
    """Возвращает разделы, блоки с ID и все прочие текстовые блоки (для modal-режима)."""
    sections: list[Section] = []
    id_blocks: list[_Block] = []
    plain_blocks: list[_Block] = []
    cur: Optional[_Block] = None
    pdf = doc.format == "pdf"
    hints = {h.start: h.level for h in doc.heading_hints}

    def close() -> None:
        nonlocal cur
        if cur is not None:
            (id_blocks if cur.doc_id else plain_blocks).append(cur)
            cur = None

    raw_lines = doc.text.split("\n")
    starts, pos = [], 0
    for raw in raw_lines:
        starts.append(pos)
        pos += len(raw) + 1
    table_rows = _table_requirements(raw_lines, starts)  # индекс строки -> блок требования из таблицы
    table_lines = set(table_rows) | _table_header_lines(raw_lines)

    for i, raw in enumerate(raw_lines):
        line_start, line_end = starts[i], starts[i] + len(raw)
        line = raw.strip()

        if i in table_lines:
            close()
            if i in table_rows:
                id_blocks.append(table_rows[i])
            continue

        if not line:
            if not pdf:
                close()
            continue

        h = _heading(line, doc.format, hints.get(line_start), font_headings=pdf and bool(hints))
        if h:
            close()
            num, title, level = h
            sections.append(
                Section(
                    number=num,
                    title=title,
                    heading=_clean(line.lstrip("#")),
                    level=level,
                    page=doc.page_at(line_start),
                    start=line_start,
                )
            )
            continue

        found = _id_line(line) or _num_req(line)
        if found:
            close()
            cur = _Block(start=line_start, end=line_end, lines=[found[1]], doc_id=found[0])
            continue

        if _BULLET_RE.match(raw):
            close()
            cur = _Block(start=line_start, end=line_end, lines=[_BULLET_RE.sub("", raw, count=1)])
            continue

        if cur is None:
            cur = _Block(start=line_start, end=line_end, lines=[line])
        else:
            cur.lines.append(line)
            cur.end = line_end
    close()
    return sections, id_blocks, plain_blocks


def _header_columns(cells: list[str]) -> Optional[tuple[int, Optional[int]]]:
    """(колонка требования, колонка ID) для строки-заголовка таблицы требований или None."""
    folded = [_fold(c.strip("`")) for c in cells]
    req = next((i for i, c in enumerate(folded) if _TABLE_REQ_COL_RE.search(c)), None)
    if req is None or len(cells) < 2:
        return None
    if _WEAK_REQ_COL_RE.match(folded[req]) and sum(bool(_PARAM_COL_RE.match(c)) for c in folded) >= 2:
        return None  # таблица параметров, а не требований
    ident = next((i for i, c in enumerate(folded) if i != req and _TABLE_ID_COL_RE.match(c)), None)
    return req, ident


def _table_groups(raw_lines: list[str]) -> list[list[int]]:
    groups: list[list[int]] = []
    cur: list[int] = []
    for i, raw in enumerate(raw_lines):
        if raw.strip() and _is_table_line(raw):
            cur.append(i)
        else:
            if cur:
                groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def _table_header_lines(raw_lines: list[str]) -> set[int]:
    out: set[int] = set()
    for g in _table_groups(raw_lines):
        if _header_columns(_table_cells(raw_lines[g[0]])):
            out.add(g[0])
            out.update(i for i in g if _TABLE_SEP_RE.match(raw_lines[i].strip()))
    return out


def _table_requirements(raw_lines: list[str], starts: list[int]) -> dict[int, _Block]:
    """Строки таблиц требований → блоки (одна строка — одно требование)."""
    out: dict[int, _Block] = {}
    for g in _table_groups(raw_lines):
        header = _table_cells(raw_lines[g[0]])
        cols = _header_columns(header)
        if cols is None:
            continue
        req_col, id_col = cols
        for i in g[1:]:
            raw = raw_lines[i]
            if _TABLE_SEP_RE.match(raw.strip()):
                continue
            cells = _table_cells(raw)
            if len(cells) != len(header):
                continue
            text = _clean(cells[req_col])
            if len(text.split()) < 3:  # пустые и служебные строки
                continue
            doc_id = _clean(cells[id_col]).rstrip(".") if id_col is not None else ""
            pos = raw.find(cells[req_col])
            start = starts[i] + max(pos, 0)
            attrs = {_clean(h): _clean(c) for j, (h, c) in enumerate(zip(header, cells))
                     if j not in (req_col, id_col) and _clean(h) and _clean(c)}
            out[i] = _Block(start=start, end=start + len(cells[req_col]), lines=[cells[req_col]],
                            doc_id=doc_id or None, table=True, attributes=attrs)
    return out


def _section_bodies(doc: Document, sections: list[Section]) -> list[tuple[Optional[Section], int, int]]:
    """Собственный текст каждого раздела (от строки заголовка до следующего заголовка любого уровня)."""
    out: list[tuple[Optional[Section], int, int]] = []
    first = sections[0].start if sections else len(doc.text)
    if first > 0:
        out.append((None, 0, first))
    for i, s in enumerate(sections):
        a = doc.text.find("\n", s.start)
        a = len(doc.text) if a < 0 else a + 1
        b = sections[i + 1].start if i + 1 < len(sections) else len(doc.text)
        out.append((s, min(a, b), b))
    return out


def _section_path(sections: list[Section], offset: int) -> Optional[str]:
    """«Часть B. REST API › Параметры запроса › Query-параметры» — раздел с родительскими."""
    i = bisect.bisect_right([s.start for s in sections], offset) - 1
    if i < 0:
        return None
    top = min(s.level for s in sections)
    title_only = sum(s.level == top for s in sections) == 1  # единственный заголовок верхнего уровня — название
    path = [sections[i]]
    for s in reversed(sections[:i]):
        if s.level < path[0].level and not (title_only and s.level == top):
            path.insert(0, s)
    return " › ".join(s.label for s in path)


def _section_at(sections: list[Section], offset: int) -> Optional[str]:
    starts = [s.start for s in sections]
    i = bisect.bisect_right(starts, offset) - 1
    return sections[i].label if i >= 0 else None


# ---------------------------------------------------------------- LLM-сегментация


class _SegItem(BaseModel):
    quote: str = Field(..., description="Дословная цитата требования целиком")
    doc_id: Optional[str] = Field(None, description="ID требования, если он явно указан в тексте")


class _SegResponse(BaseModel):
    requirements: list[_SegItem] = Field(default_factory=list)


def _chunks(doc: Document, sections: list[Section], max_chars: int = LLM_CHUNK_CHARS) -> list[tuple[int, int]]:
    """Делит текст на куски ≤ max_chars по границам разделов (или строк)."""
    bounds = sorted({0, *[s.start for s in sections], len(doc.text)})
    pieces: list[tuple[int, int]] = []
    for a, b in zip(bounds, bounds[1:]):
        while b - a > max_chars:  # длинный раздел режем по строкам
            cut = doc.text.rfind("\n", a, a + max_chars)
            cut = cut if cut > a else a + max_chars
            pieces.append((a, cut))
            a = cut
        if b > a:
            pieces.append((a, b))
    chunks: list[tuple[int, int]] = []
    for a, b in pieces:
        if chunks and b - chunks[-1][0] <= max_chars:
            chunks[-1] = (chunks[-1][0], b)
        else:
            chunks.append((a, b))
    return chunks


def _segment_llm(
    doc: Document, sections: list[Section], llm: LLMClient
) -> tuple[list[tuple[int, int, Optional[str]]], list[str]]:
    system = (PROMPTS_DIR / "segment_system.md").read_text(encoding="utf-8")
    spans: list[tuple[int, int, Optional[str]]] = []
    warnings: list[str] = []
    chunks = _chunks(doc, sections)

    def ask(chunk: tuple[int, int]) -> dict:
        a, b = chunk
        return llm.generate_json(system, f"Фрагмент документа «{doc.name}»:\n<<<\n{doc.text[a:b]}\n>>>", _SegResponse)

    for (a, b), resp in zip(chunks, llm.map(ask, chunks)):  # куски — параллельно
        for item in resp["requirements"]:
            span = locate(item["quote"], doc.text, a, b) or locate(item["quote"], doc.text)
            if span is None:
                warnings.append(f"LLM-цитата не найдена в документе, отброшена: «{item['quote'][:100]}»")
                continue
            end = span[1]
            while end < len(doc.text) and doc.text[end] in ".;":  # вернуть финальную точку
                end += 1
            span = (span[0], end)
            doc_id = (item.get("doc_id") or "").strip() or None
            if doc_id:
                line_start = doc.text.rfind("\n", 0, span[0]) + 1
                if doc_id not in doc.text[line_start : span[1]]:
                    doc_id = None  # ID не подтверждён текстом
            spans.append((span[0], span[1], doc_id))

    # убрать дубли/пересечения: оставляем более длинный фрагмент
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    result: list[tuple[int, int, Optional[str]]] = []
    for s in spans:
        if result and s[0] < result[-1][1]:
            if (s[1] - s[0]) > (result[-1][1] - result[-1][0]):
                result[-1] = s
            continue
        result.append(s)
    return result, warnings


# ---------------------------------------------------------------- публичный API


def segment(doc: Document, llm: Optional[LLMClient] = None) -> SegmentationResult:
    sections, id_blocks, plain_blocks = _scan(doc)
    warnings: list[str] = []

    if len(id_blocks) >= MIN_REGEX_REQS:
        reqs: list[Requirement] = []
        seen: dict[str, int] = {}
        n_noid = 0
        for b in sorted(id_blocks, key=lambda b: b.start):
            if b.doc_id:
                seen[b.doc_id] = seen.get(b.doc_id, 0) + 1
                report_id = b.doc_id if seen[b.doc_id] == 1 else f"{b.doc_id}#{seen[b.doc_id]}"
                if seen[b.doc_id] > 1:
                    warnings.append(f"ID {b.doc_id} встречается в документе повторно")
            else:  # строка таблицы без колонки ID
                n_noid += 1
                report_id = f"R-{n_noid:03d}"
            req = _make_req(doc, sections, report_id, b.doc_id or NO_DOC_ID, b.start, b.end, b.text)
            req.attributes = b.attributes
            reqs.append(req)
        method = "table" if any(b.table for b in id_blocks) else "regex"
        if llm is not None:
            extra, w = _segment_mixed(doc, sections, id_blocks, llm, first=n_noid + 1)
            warnings += w
            if extra:
                reqs = sorted(reqs + extra, key=lambda r: r.start)
                method = "mixed"
        return SegmentationResult(requirements=reqs, sections=sections, method=method, warnings=warnings)

    if llm is not None:
        spans, warnings = _segment_llm(doc, sections, llm)
        reqs = [
            _make_req(doc, sections, f"R-{i:03d}", doc_id or NO_DOC_ID, s, e, _clean(doc.text[s:e]))
            for i, (s, e, doc_id) in enumerate(spans, start=1)
        ]
        return SegmentationResult(requirements=reqs, sections=sections, method="llm", warnings=warnings)

    warnings.append("ID требований не найдены, LLM недоступна — выделение по формулировкам «должен/может»")
    blocks = sorted(id_blocks + [b for b in plain_blocks if _is_modal(b.text)], key=lambda b: b.start)
    reqs = [
        _make_req(doc, sections, f"R-{i:03d}", b.doc_id or NO_DOC_ID, b.start, b.end, b.text)
        for i, b in enumerate(blocks, start=1)
    ]
    return SegmentationResult(requirements=reqs, sections=sections, method="modal", warnings=warnings)


def _mixed_candidates(
    doc: Document, sections: list[Section], id_blocks: list["_Block"]
) -> list[tuple[Section, int, int]]:
    """Разделы без требований с ID, где может быть нормативный текст (не служебные, не пустые)."""
    out = []
    for sec, a, b in _section_bodies(doc, sections):
        if sec is None or any(a <= x.start < b for x in id_blocks):
            continue
        if _SKIP_SECTION_RE.search(_fold(sec.title)) or len(doc.text[a:b].strip()) < MIXED_MIN_CHARS:
            continue
        out.append((sec, a, b))
    if sum(len(doc.text[a:b].strip()) for _, a, b in out) < MIXED_MIN_TOTAL:
        return []  # почти всё с ID, остаток — вводные абзацы: смешанный режим не нужен
    return out


def _table_context(doc: Document, pos: int) -> Optional[tuple[int, int, str]]:
    """Строка таблицы, в которой лежит pos: (начало, конец строки, заголовок таблицы) или None."""
    ls = doc.text.rfind("\n", 0, pos) + 1
    le = doc.text.find("\n", pos)
    le = len(doc.text) if le < 0 else le
    if not _is_table_line(doc.text[ls:le]) or _TABLE_SEP_RE.match(doc.text[ls:le].strip()):
        return None
    head = ls
    while head > 0:  # вверх до первой строки таблицы
        prev = doc.text.rfind("\n", 0, head - 1) + 1
        if not doc.text[prev : head - 1].strip() or not _is_table_line(doc.text[prev : head - 1]):
            break
        head = prev
    he = doc.text.find("\n", head)
    header = " | ".join(_clean(c.strip("`")) for c in _table_cells(doc.text[head:he]))
    return ls, le, header


def _segment_mixed(
    doc: Document, sections: list[Section], id_blocks: list["_Block"], llm: LLMClient, first: int = 1
) -> tuple[list[Requirement], list[str]]:
    """Смешанный режим: требования с ID уже есть, разделы без ID (нефункциональные, интеграция, спецификация
    API, таблицы параметров, критерии приёмки…) размечает LLM. Цитаты проверяются по тексту своего раздела."""
    cands = _mixed_candidates(doc, sections, id_blocks)
    if not cands:
        return [], []
    system = (PROMPTS_DIR / "segment_system.md").read_text(encoding="utf-8") + "\n\n" + \
        (PROMPTS_DIR / "segment_mixed.md").read_text(encoding="utf-8")
    chunks: list[list[tuple[Section, int, int]]] = []
    for c in cands:  # разделы подряд, кусок ≤ LLM_CHUNK_CHARS
        if chunks and sum(b - a for _, a, b in chunks[-1]) + (c[2] - c[1]) <= LLM_CHUNK_CHARS:
            chunks[-1].append(c)
        else:
            chunks.append([c])

    def ask(chunk: list[tuple[Section, int, int]]) -> dict:
        parts = [f"### Раздел: {_section_path(sections, a)}\n{doc.text[a:b].strip()}" for _, a, b in chunk]
        user = (f"Документ «{doc.name}». Требования с ID уже выделены. Ниже — только разделы без ID:\n<<<\n"
                + "\n\n".join(parts) + "\n>>>")
        return llm.generate_json(system, user, _SegResponse)

    warnings: list[str] = []
    spans: list[tuple[int, int]] = []
    for chunk, resp in zip(chunks, llm.map(ask, chunks)):
        for item in resp["requirements"]:
            span = next((s for _, a, b in chunk if (s := locate(item["quote"], doc.text, a, b))), None)
            if span is None:
                warnings.append(f"LLM-цитата (смешанный режим) не найдена в разделах без ID, отброшена: "
                                f"«{item['quote'][:100]}»")
                continue
            tbl = _table_context(doc, span[0])
            if tbl:  # строка таблицы — целиком
                span = (tbl[0], tbl[1])
            else:
                end = span[1]
                while end < len(doc.text) and doc.text[end] in ".;":
                    end += 1
                span = (span[0], end)
            if any(s[0] < span[1] and span[0] < s[1] for s in spans):
                continue  # уже есть (та же строка таблицы или пересечение)
            spans.append(span)

    reqs: list[Requirement] = []
    for i, (s, e) in enumerate(sorted(spans), start=first):
        tbl = _table_context(doc, s)
        text = _clean(doc.text[s:e])
        attrs: dict[str, str] = {}
        m = None if tbl else _BULLET_RE.match(doc.text[s:e])
        if m:  # маркер списка («1.», «*») — не часть формулировки
            s += m.end()
            text = _clean(doc.text[s:e])
        if tbl:
            cells = _table_cells(doc.text[s:e])
            text = " | ".join(_clean(c) for c in cells)
            k = doc.text.find(text, s, e)
            if k >= 0:  # позиция — точно по тексту строки (без крайних «|»)
                s, e = k, k + len(text)
            attrs = {"Колонки таблицы": tbl[2], "Строка таблицы": _clean(cells[0].strip("`")) if cells else ""}
        req = _make_req(doc, sections, f"R-{i:03d}", NO_DOC_ID, s, e, text)
        req.section = _section_path(sections, s)
        req.attributes = attrs
        reqs.append(req)
    return reqs, warnings


def _make_req(
    doc: Document, sections: list[Section], report_id: str, doc_id: str, start: int, end: int, text: str
) -> Requirement:
    return Requirement(
        report_id=report_id,
        doc_id=doc_id,
        section=_section_at(sections, start),
        page=doc.page_at(start),
        text=text,
        start=start,
        end=end,
    )
