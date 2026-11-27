"""Веб-интерфейс: загрузка → SSE-прогресс → report.json → скачивание (LLM подменена фейком)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_report import SchemaLLM
from validator.web import app as web

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "make_llm", lambda: (SchemaLLM(), "fake", "fake-model"))
    return TestClient(web.create_app(tmp_path))


def _events(client, jid):
    with client.stream("GET", f"/api/jobs/{jid}/events") as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        return [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")]


def test_index(client):
    resp = client.get("/")
    assert resp.status_code == 200 and "Проверка ТЗ" in resp.text and "/static/app.js" in resp.text
    assert client.get("/static/app.css").status_code == 200


def test_upload_progress_report_download(client):
    data = (FIX / "sample_requirements.md").read_bytes()
    resp = client.post("/api/jobs", files={"file": ("sample_requirements.md", data, "text/markdown")})
    assert resp.status_code == 200
    jid = resp.json()["id"]

    events = _events(client, jid)
    stages = [e["stage"] for e in events if e["type"] == "stage"]
    assert stages == [1, 2, 3, 4, 5, 6]
    assert any(e["type"] == "batch" for e in events)
    assert events[-1] == {"type": "done"}

    report = client.get(f"/api/jobs/{jid}/report").json()
    assert report["summary"]["requirements"] == 26
    assert report["verdict"]["title"] and report["passport"]["document"] == "sample_requirements.md"

    for fmt, marker in (("md", "## 1. Паспорт запуска"), ("html", "<table>"), ("json", '"passport"')):
        dl = client.get(f"/api/jobs/{jid}/download/{fmt}")
        assert dl.status_code == 200 and marker in dl.text
        assert "attachment" in dl.headers["content-disposition"]


def test_upload_rejects_unknown_format(client):
    resp = client.post("/api/jobs", files={"file": ("photo.png", b"\x89PNG", "image/png")})
    assert resp.status_code == 400 and "PDF" in resp.json()["error"]


def test_llm_error_is_reported_calmly(client, monkeypatch):
    from validator.config import ConfigError

    def no_key():
        raise ConfigError("нет ключа")

    monkeypatch.setattr(web, "make_llm", no_key)
    resp = client.post("/api/jobs", files={"file": ("a.md", b"# T\n\n- FR-01. X.", "text/markdown")})
    events = _events(client, resp.json()["id"])
    assert events[-1]["type"] == "error" and ".env" in events[-1]["message"]


def test_example_opens_without_key(client, monkeypatch):
    monkeypatch.setattr(web, "make_llm", lambda: pytest.fail("пример не должен обращаться к API"))
    resp = client.post("/api/example")
    assert resp.status_code == 200
    events = _events(client, resp.json()["id"])
    assert events[-1] == {"type": "done"}
    report = client.get(f"/api/jobs/{resp.json()['id']}/report").json()
    assert report["summary"]["requirements"] > 0


def test_unknown_job(client):
    assert client.get("/api/jobs/nope/report").status_code == 404


def test_live_events_document_and_csv(client):
    data = (FIX / "sample_requirements.md").read_bytes()
    jid = client.post("/api/jobs", files={"file": ("sample_requirements.md", data, "text/markdown")}).json()["id"]
    events = _events(client, jid)

    reqs = next(e for e in events if e["type"] == "requirements")
    assert len(reqs["items"]) == 26 and reqs["items"][0]["id"] == "FR-01"
    found = [e for e in events if e["type"] == "found"]
    assert found and any("FR-02" in e["by_req"] for e in found)
    assert any(e["type"] == "set" for e in events)

    doc = client.get(f"/api/jobs/{jid}/document").json()
    assert doc["text"] and doc["sections"] and doc["marks"]
    for m in doc["marks"]:  # каждая отметка — реальный фрагмент текста
        assert 0 <= m["start"] < m["end"] <= len(doc["text"])
    link = next(c for c in doc["contradictions"] if {e["req"] for e in c["ends"]} == {"FR-07", "FR-18"})
    assert "500 000" in doc["text"][link["ends"][0]["start"]:link["ends"][0]["end"]] + \
        doc["text"][link["ends"][1]["start"]:link["ends"][1]["end"]]

    csv_resp = client.get(f"/api/jobs/{jid}/download/csv")
    assert csv_resp.status_code == 200 and "attachment" in csv_resp.headers["content-disposition"]
    body = csv_resp.content.decode("utf-8")
    assert body.startswith("﻿№;Требование;")
    assert "FR-02;" in body and "противоречие" in body
