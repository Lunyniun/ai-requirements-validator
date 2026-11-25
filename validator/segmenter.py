"""Разбиение документа на отдельные требования + список разделов.

1. Regex: строки с ID (FR-01, REQ-001, NFR-1, ТТ-3, УТ-1) или с многоуровневой нумерацией
   (3.2.1) и модальным глаголом. Многострочные требования собираются до следующего ID,
   заголовка, пункта списка или пустой строки (в PDF пустых строк нет).
2. Если требований с явными ID меньше MIN_REGEX_REQS — LLM-сегментация: модель возвращает
   дословные цитаты, каждая ищется в тексте (quote_verify.locate); ненайденные отбрасываются.
   Без LLM — запасной вариант: абзацы/пункты с формулировками «должен/может/shall/must».
3. Требованиям без ID документа присваиваются R-001, R-002…, doc_id = «—».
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

_ID_CORE = r"[A-ZА-ЯЁ]{1,6}[-_]\d{1,4}(?:\.\d{1,3})*"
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

_MODAL_RE = re.compile(
    r"\b(?:долж(?:ен|на|но|ны)|обязан\w*|может|могут|shall|must|should)\b", re.IGNORECASE
)


def _clean(text: str) -> str:
    text = text.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip()


def _is_modal(text: str) -> bool:
    return bool(_MODAL_RE.search(text))


def _heading(line: str, fmt: str, hint_level: Optional[int] = None) -> Optional[tuple[str, str, int]]:
    """(номер, заголовок, уровень) или None. hint_level — уровень по шрифту (PDF)."""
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
    if fmt == "md":
        return None  # в markdown заголовки — только через #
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

    offset = 0
    for raw in doc.text.split("\n"):
        line_start, line_end = offset, offset + len(raw)
        offset = line_end + 1
        line = raw.strip()

        if not line:
            if not pdf:
                close()
            continue

        h = _heading(line, doc.format, hints.get(line_start))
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
    for a, b in _chunks(doc, sections):
        user = f"Фрагмент документа «{doc.name}»:\n<<<\n{doc.text[a:b]}\n>>>"
        resp = llm.generate_json(system, user, _SegResponse)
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
        for b in id_blocks:
            assert b.doc_id
            seen[b.doc_id] = seen.get(b.doc_id, 0) + 1
            report_id = b.doc_id if seen[b.doc_id] == 1 else f"{b.doc_id}#{seen[b.doc_id]}"
            if seen[b.doc_id] > 1:
                warnings.append(f"ID {b.doc_id} встречается в документе повторно")
            reqs.append(_make_req(doc, sections, report_id, b.doc_id, b.start, b.end, b.text))
        return SegmentationResult(requirements=reqs, sections=sections, method="regex", warnings=warnings)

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
