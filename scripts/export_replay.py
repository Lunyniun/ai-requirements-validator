"""Папка воспроизведения без ключа: replay/<имя_документа>/ с ответами LLM ровно одного прогона.

    python scripts/export_replay.py <документ> [--out replay/<имя>]

1. Прогоняет документ тем же пайплайном, что и `python -m validator` (ответы берутся из cache/ или из API).
2. Копирует в папку только файлы кэша, запрошенные этим прогоном, + replay.json (провайдер, модель, документ).
3. Проверяет, что в папке нет секретов (ключей API), и что воспроизведение из неё проходит без API.

Затем: python -m validator <документ> <отчёт> --replay replay/<имя>
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from validator.config import ConfigError, load_settings  # noqa: E402
from validator.llm import LLMError, get_client  # noqa: E402
from validator.llm.base import DEFAULT_CACHE_DIR  # noqa: E402
from validator.llm.replay import META_FILE, load_replay  # noqa: E402
from validator.pipeline import agent_version, file_fingerprint, run  # noqa: E402

SECRET_RES = [
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),  # OpenAI/DeepSeek/OpenRouter
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),  # Google
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),  # Groq
    # слово «Authorization»/«Bearer $TOKEN» встречается в самих ТЗ (пример CURL) и в цитатах модели —
    # секретом считаем только присвоенное значение, похожее на настоящий токен
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}=*"),
    re.compile(r"(?i)\bapi[_-]?key\b\s*[\"':=]\s*[\"']?[A-Za-z0-9._-]{20,}"),
]


def scan_secrets(folder: Path, extra: list[str]) -> list[str]:
    """Находки: шаблоны ключей и дословные значения ключей из настроек."""
    found = []
    for path in sorted(folder.rglob("*.json")):
        text = path.read_text(encoding="utf-8")
        for rx in SECRET_RES:
            if rx.search(text):
                found.append(f"{path.name}: шаблон {rx.pattern}")
        for value in extra:
            if value and value in text:
                found.append(f"{path.name}: значение ключа из .env")
    return found


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input", type=Path)
    p.add_argument("--out", type=Path, help="по умолчанию replay/<имя документа без расширения>")
    args = p.parse_args()
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(errors="replace")  # type: ignore[attr-defined]

    out = args.out or ROOT / "replay" / args.input.stem
    version = agent_version()  # до перезаписи папки: иначе git describe увидит изменения и добавит -dirty
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    llm = get_client(settings, use_cache=True)

    print(f"Прогон {args.input} (провайдер {settings.provider}, модель {settings.model})…")
    try:
        result = run(args.input, llm, provider=settings.provider, model=settings.model, progress=print)
    except LLMError as exc:
        print(f"Ошибка LLM: {exc}", file=sys.stderr)
        return 6

    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    copied = 0
    for key in sorted(llm.used_keys):
        src = DEFAULT_CACHE_DIR / key[:2] / f"{key}.json"
        if not src.is_file():
            print(f"! нет файла кэша для {key[:12]}… — ответ не сохранился", file=sys.stderr)
            continue
        dst = out / key[:2] / f"{key}.json"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        copied += 1
    size, sha = file_fingerprint(args.input)
    meta = {
        "provider": settings.provider,
        "model": settings.model,
        "document": args.input.name,
        "document_sha256": sha,
        "agent_version": version,
        "responses": copied,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (out / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Скопировано ответов: {copied} → {out}")

    leaks = scan_secrets(out, [settings.openai_compat_api_key or "", settings.gemini_api_key or ""])
    if leaks:
        shutil.rmtree(out)
        print("ОШИБКА: в ответах найдены похожие на секреты строки — папка удалена:\n  " + "\n  ".join(leaks),
              file=sys.stderr)
        return 3
    print("Секретов в папке не найдено.")

    replayed = run(args.input, load_replay(out), provider=meta["provider"], model=meta["model"])
    same = [v.model_dump() for v in replayed.req_violations + replayed.set_violations] == \
        [v.model_dump() for v in result.req_violations + result.set_violations]
    print(f"Контрольное воспроизведение без API: {'совпадает' if same else 'РАСХОДИТСЯ'} "
          f"({len(replayed.req_violations) + len(replayed.set_violations)} нарушений).")
    print(f"Команда: python -m validator {args.input.as_posix()} output/report.md --replay {out.relative_to(ROOT).as_posix()}")
    return 0 if same else 4


if __name__ == "__main__":
    sys.exit(main())
