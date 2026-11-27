"""Экспорт дефектов в CSV для Excel и трекеров задач (Jira, YouTrack): одна строка — один дефект."""

from __future__ import annotations

import csv
import io
from typing import Any

SEV_RU = {"critical": "Критично", "major": "Существенно", "minor": "Незначительно"}
COLUMNS = ["№", "Требование", "ID в документе", "Раздел", "Критерий", "Критичность", "Пункт стандарта",
           "Цитата", "Место", "Пояснение", "Как исправить", "Связанные требования"]


def defects_csv(report: dict[str, Any]) -> bytes:
    """Уникальные нарушения (без ссылок see_also), сначала по требованиям, затем набора.
    UTF-8 с BOM и разделитель «;» — Excel открывает кириллицу без настройки."""
    reqs = {r["report_id"]: r for r in report.get("requirements", [])}
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    w.writerow(COLUMNS)
    n = 0
    for v in report.get("requirement_violations", []) + report.get("set_violations", []):
        if v.get("see_also"):
            continue
        n += 1
        rid = v.get("requirement_id") or ""
        req = reqs.get(rid, {})
        doc_id = req.get("doc_id", "")
        w.writerow([
            v.get("id") or f"D-{n:03d}",
            rid or "набор",
            "" if doc_id in ("—", rid) else doc_id,
            req.get("section") or "",
            v.get("criterion", ""),
            SEV_RU.get(v.get("severity"), v.get("severity", "")),
            v.get("standard_ref", ""),
            v.get("quote", ""),
            v.get("location", ""),
            v.get("explanation", ""),
            v.get("fix_suggestion", ""),
            ", ".join(v.get("related_requirement_ids") or []),
        ])
    return ("﻿" + buf.getvalue()).encode("utf-8")
