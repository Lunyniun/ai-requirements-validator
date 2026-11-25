"""Самопроверка тестовых фикстур: цитаты из expected_defects.json реально есть в MD/PDF/no-ids."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pdfplumber
import pytest

FIX = Path(__file__).parent / "fixtures"
MD = (FIX / "sample_requirements.md").read_text(encoding="utf-8")
NO_IDS = (FIX / "sample_no_ids.md").read_text(encoding="utf-8")
DEFECTS = json.loads((FIX / "expected_defects.json").read_text(encoding="utf-8"))
REQ_IDS = re.findall(r"\*\*((?:FR|NFR)-\d+)\.\*\*", MD)


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("**", "")).strip()


@pytest.fixture(scope="module")
def pdf_pages() -> list[str]:
    with pdfplumber.open(FIX / "sample_requirements.pdf") as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


def test_requirement_ids():
    assert len(REQ_IDS) == 26
    assert len(set(REQ_IDS)) == len(REQ_IDS)


def test_defect_refs_exist():
    for d in DEFECTS:
        if d["req_id"] is not None:
            assert d["req_id"] in REQ_IDS, d
        for rel in d.get("related_req_ids", []):
            assert rel in REQ_IDS, d
        assert d["severity"] in {"critical", "major", "minor"}


def test_about_five_clean_requirements():
    defective = {d["req_id"] for d in DEFECTS if d["req_id"]}
    clean = [r for r in REQ_IDS if r not in defective]
    assert clean == ["FR-01", "FR-03", "FR-06", "FR-08", "NFR-02", "NFR-07"]


def test_contradictions_are_symmetric():
    pairs = {(d["req_id"], r) for d in DEFECTS if d["criterion"] == "противоречие" for r in d["related_req_ids"]}
    assert len(pairs) == 4
    assert all((b, a) in pairs for a, b in pairs)


@pytest.mark.parametrize("d", [d for d in DEFECTS if d.get("quote")], ids=lambda d: f"{d['req_id']}:{d['criterion']}")
def test_quote_in_md_and_no_ids(d):
    assert norm(d["quote"]) in norm(MD)
    assert norm(d["quote"]) in norm(NO_IDS)


def test_no_ids_has_no_ids():
    assert not re.search(r"\b(?:FR|NFR)-\d+\b", NO_IDS)
    assert NO_IDS.count("\n- ") == MD.count("\n- ")


def test_pdf_cyrillic_and_quotes(pdf_pages):
    assert len(pdf_pages) >= 2
    full = norm(" ".join(pdf_pages))
    assert "Функциональные требования" in full
    for rid in REQ_IDS:
        assert f"{rid}." in full
    for d in DEFECTS:
        if d.get("quote"):
            assert norm(d["quote"]) in full, d["quote"]
