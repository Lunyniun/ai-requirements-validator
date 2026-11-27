"""Веб-интерфейс поверх пайплайна: загрузка документа, прогресс через SSE, результат из report.json.

Файлы и отчёты — во временной папке процесса (не в репозитории). CLI не затрагивается.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from .. import pipeline, report
from ..config import ConfigError, load_settings
from ..checks_set import SET_CHECKS
from . import document as document_view
from . import view as report_view
from .export import defects_csv

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
FORMATS = {".pdf", ".docx", ".md", ".txt"}
MAX_BYTES = 20 * 1024 * 1024
STAGES = ["Загрузка", "Разбиение", "Правила", "Анализ требований", "Анализ набора", "Отчёт"]
EXAMPLE_DOC = ROOT / "input" / "requirements.md"
EXAMPLE_REPLAY = ROOT / "replay" / "requirements"
EXAMPLE_DIR = ROOT / "examples" / "requirements"

_STAGE_RE = re.compile(r"^\[(\d)/6\]")
_BATCH_RE = re.compile(r"пачка (\d+)/(\d+)")


@dataclass
class Job:
    id: str
    name: str
    folder: Path
    events: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    result: Optional[pipeline.AnalysisResult] = None  # исходный результат — для настроек отчёта
    view: report_view.ViewSettings = field(default_factory=report_view.ViewSettings)
    write_lock: threading.Lock = field(default_factory=threading.Lock)

    def emit(self, **event: Any) -> None:
        with self.lock:
            self.events.append(event)
            if event.get("type") in ("done", "error"):
                self.done = True


class Jobs:
    def __init__(self, base: Path):
        self.base = base
        self.items: dict[str, Job] = {}

    def new(self, name: str) -> Job:
        jid = uuid.uuid4().hex[:12]
        folder = self.base / jid
        folder.mkdir(parents=True)
        job = Job(jid, name, folder)
        self.items[jid] = job
        return job

    def get(self, jid: str) -> Job:
        job = self.items.get(jid)
        if job is None:
            raise HTTPException(404, "Проверка не найдена")
        return job


def make_llm():
    """Клиент LLM для загруженного документа (подменяется в тестах)."""
    from ..llm import get_client

    settings = load_settings()
    return get_client(settings), settings.provider, settings.model


def make_replay_llm():
    from ..llm.replay import load_replay

    llm = load_replay(EXAMPLE_REPLAY)
    return llm, llm.provider, llm.model


def _error_text(exc: Exception) -> str:
    from ..llm import LLMAuthError, LLMError, LLMPaymentError, LLMReplayMissError

    if isinstance(exc, ConfigError):
        return "Не задан ключ API. Скопируйте .env.example в .env и укажите ключ, затем перезапустите сервер."
    if isinstance(exc, LLMPaymentError):
        return "У провайдера LLM закончился баланс. Пополните счёт DeepSeek и повторите проверку."
    if isinstance(exc, LLMAuthError):
        return "Провайдер LLM отклонил ключ API. Проверьте ключ в .env."
    if isinstance(exc, LLMReplayMissError):
        return "Сохранённых ответов модели для этого документа нет."
    if isinstance(exc, LLMError):
        return f"Ошибка обращения к LLM: {exc}"
    if isinstance(exc, ValueError):
        return f"Не удалось прочитать документ: {exc}"
    return f"Проверка прервалась: {exc}"


def _write(job: Job) -> None:
    """Отчёт (MD, HTML, JSON) и данные режима «Документ» — по исходному результату с учётом настроек."""
    with job.write_lock:
        res = report_view.apply(job.result, job.view)
        report.write(res, job.folder / "report.md", html=True)
        (job.folder / "document.json").write_text(json.dumps(document_view.build(res), ensure_ascii=False),
                                                  encoding="utf-8")


def _parse_skip(raw: str) -> frozenset[str]:
    skip = frozenset(x.strip() for x in raw.split(",") if x.strip())
    unknown = skip - set(SET_CHECKS)
    if unknown:
        raise ValueError(f"неизвестные проверки: {', '.join(sorted(unknown))}")
    return skip


def _run(job: Job, path: Path, llm_factory, skip: frozenset[str] = frozenset()) -> None:
    def progress(msg: str) -> None:
        m = _STAGE_RE.match(msg.strip())
        if m:
            job.emit(type="stage", stage=int(m.group(1)), total=6)
            return
        b = _BATCH_RE.search(msg)
        if b:
            job.emit(type="batch", done=int(b.group(1)), total=int(b.group(2)))

    def event(kind: str, data: dict) -> None:
        job.emit(type=kind, **data)

    try:
        llm, provider, model = llm_factory()
        job.result = pipeline.run(path, llm, provider=provider, model=model, progress=progress, events=event,
                                  skip_set_checks=skip)
        (job.folder / "report.full.json").write_text(
            json.dumps(report.to_json(job.result), ensure_ascii=False), encoding="utf-8")
        _write(job)
        job.emit(type="done")
    except Exception as exc:  # noqa: BLE001 — любая ошибка показывается в интерфейсе
        job.emit(type="error", message=_error_text(exc))


def _copy_example(job: Job) -> None:
    for ext in ("md", "html", "json"):
        shutil.copyfile(EXAMPLE_DIR / f"report.{ext}", job.folder / f"report.{ext}")
    for i in range(1, 7):
        job.emit(type="stage", stage=i, total=6)
    job.emit(type="done")


def create_app(workdir: Optional[Path] = None) -> FastAPI:
    base = workdir or Path(tempfile.mkdtemp(prefix="validator-web-"))
    jobs = Jobs(base)
    app = FastAPI(title="Проверка ТЗ", docs_url=None, redoc_url=None)
    app.state.jobs = jobs
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=True)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return env.get_template("index.html").render(stages=STAGES, formats=", ".join(
            f.lstrip(".").upper() for f in sorted(FORMATS, key=[".pdf", ".docx", ".md", ".txt"].index)))

    @app.post("/api/jobs")
    async def upload(file: UploadFile = File(...), skip: str = Form("")) -> JSONResponse:
        try:
            skip_set = _parse_skip(skip)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        name = Path(file.filename or "документ").name
        if Path(name).suffix.lower() not in FORMATS:
            return JSONResponse({"error": "Поддерживаются PDF, DOCX, MD и TXT."}, status_code=400)
        data = await file.read()
        if not data:
            return JSONResponse({"error": "Файл пустой."}, status_code=400)
        if len(data) > MAX_BYTES:
            return JSONResponse({"error": "Файл больше 20 МБ."}, status_code=400)
        job = jobs.new(name)
        path = job.folder / name
        path.write_bytes(data)
        threading.Thread(target=_run, args=(job, path, make_llm, skip_set), daemon=True).start()
        return JSONResponse({"id": job.id, "name": name})

    @app.post("/api/example")
    def example(skip: str = Body("", embed=True)) -> JSONResponse:
        try:
            skip_set = _parse_skip(skip)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        job = jobs.new(EXAMPLE_DOC.name)
        if EXAMPLE_DOC.is_file() and EXAMPLE_REPLAY.is_dir():
            path = job.folder / EXAMPLE_DOC.name
            shutil.copyfile(EXAMPLE_DOC, path)
            threading.Thread(target=_run, args=(job, path, make_replay_llm, skip_set), daemon=True).start()
        elif (EXAMPLE_DIR / "report.json").is_file():  # клон без документа организаторов — готовый отчёт
            _copy_example(job)
        else:
            job.emit(type="error", message="Пример не найден в репозитории.")
        return JSONResponse({"id": job.id, "name": job.name})

    @app.get("/api/jobs/{jid}/events")
    async def events(jid: str) -> StreamingResponse:
        job = jobs.get(jid)

        async def stream():
            sent = 0
            while True:
                with job.lock:
                    new, finished = job.events[sent:], job.done
                for ev in new:
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                sent += len(new)
                if finished and not new:
                    return
                await asyncio.sleep(0.12)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/jobs/{jid}/report")
    def report_json(jid: str, full: bool = False) -> FileResponse:
        folder = jobs.get(jid).folder
        path = folder / "report.full.json" if full and (folder / "report.full.json").is_file() else folder / "report.json"
        if not path.is_file():
            raise HTTPException(404, "Отчёт ещё не готов")
        return FileResponse(path, media_type="application/json")

    @app.get("/api/jobs/{jid}/view")
    def get_view(jid: str) -> JSONResponse:
        job = jobs.get(jid)
        return JSONResponse({"available": job.result is not None, **job.view.model_dump()})

    @app.post("/api/jobs/{jid}/view")
    def set_view(jid: str, settings: report_view.ViewSettings) -> JSONResponse:
        job = jobs.get(jid)
        if job.result is None:
            return JSONResponse({"error": "Настройки отчёта доступны после проверки документа."}, status_code=409)
        job.view = settings
        _write(job)
        return JSONResponse({"ok": True, **settings.model_dump()})

    @app.get("/api/jobs/{jid}/document")
    def document(jid: str) -> FileResponse:
        path = jobs.get(jid).folder / "document.json"
        if not path.is_file():  # готовый пример без исходного документа
            raise HTTPException(404, "Текст документа недоступен")
        return FileResponse(path, media_type="application/json")

    @app.get("/api/jobs/{jid}/download/{fmt}")
    def download(jid: str, fmt: str) -> FileResponse:
        if fmt not in ("md", "html", "json", "csv"):
            raise HTTPException(404, "Неизвестный формат")
        job = jobs.get(jid)
        if fmt == "csv":
            src = job.folder / "report.json"
            if not src.is_file():
                raise HTTPException(404, "Отчёт ещё не готов")
            out = job.folder / "defects.csv"
            out.write_bytes(defects_csv(json.loads(src.read_text(encoding="utf-8"))))
            return FileResponse(out, media_type="text/csv; charset=utf-8",
                                filename=f"{Path(job.name).stem}-дефекты.csv")
        path = job.folder / f"report.{fmt}"
        if not path.is_file():
            raise HTTPException(404, "Отчёт ещё не готов")
        stem = Path(job.name).stem
        media = {"md": "text/markdown", "html": "text/html", "json": "application/json"}[fmt]
        return FileResponse(path, media_type=media, filename=f"{stem}-отчёт.{fmt}")

    return app
