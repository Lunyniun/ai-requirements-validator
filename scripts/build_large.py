"""Синтетическое большое ТЗ (~120 требований) для проверки производительности и лимитов API.

Склейка разделов существующих фикстур в один документ «Платформа розничного банка»:
  - 3 модуля переводов на основе sample_requirements.md (числа в требованиях масштабированы, чтобы тексты
    модулей не совпадали дословно), ID FR-/NFR- с префиксом модуля;
  - модуль лояльности (holdout_noid.src.md) и модуль онлайн-кредита (строки таблицы holdout_table.docx).
Это не эталонная фикстура: дефекты не размечены, файл нужен для замера времени/токенов/ошибок.

    python scripts/build_large.py  → tests/fixtures/large/large_120.md
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_holdout import FUNCTIONAL, NONFUNCTIONAL  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
OUT = FIX / "large" / "large_120.md"

MODULES = [("P2P", "Переводы между физическими лицами", 1), ("B2C", "Переводы юридическим лицам", 2),
           ("INT", "Международные переводы", 3)]
REQ_RE = re.compile(r"^- \*\*((?:FR|NFR)-\d+)\.\*\*\s+(.*)$")
NUM_RE = re.compile(r"(?<![\w.])(\d{2,3}(?: \d{3})*)(?![\w.])")


def _scale(text: str, k: int) -> str:
    if k == 1:
        return text

    def repl(m: re.Match) -> str:
        n = int(m.group(1).replace(" ", "")) * k
        return f"{n:,}".replace(",", " ")
    return NUM_RE.sub(repl, text)


def main() -> None:
    src = (FIX / "sample_requirements.md").read_text(encoding="utf-8")
    glossary = src[src.index("### 1.3"):src.index("## 2.")].replace("### 1.3", "### 1.2")
    out = ["# Техническое задание: платформа дистанционного обслуживания розничного банка", "",
           "## 1. Общие сведения", "", "### 1.1 Назначение", "",
           "Документ объединяет требования к модулям платформы: переводы, программа лояльности, онлайн-кредит.", "",
           glossary.strip(), ""]
    n = 0
    sec = 1
    for code, title, k in MODULES:
        sec += 1
        out += [f"## {sec}. Модуль «{title}»", ""]
        sub = 0
        for line in src.splitlines():
            if line.startswith("### 3.") or line.startswith("### 4."):
                sub += 1
                out += ["", f"### {sec}.{sub} {line.split(' ', 2)[2]}", ""]
                continue
            m = REQ_RE.match(line)
            if m:
                n += 1
                out.append(f"- **{code}-{m.group(1)}.** {_scale(m.group(2), k)}")
    sec += 1
    out += ["", f"## {sec}. Модуль «Программа лояльности»", ""]
    loyalty = (FIX / "holdout" / "holdout_noid.src.md").read_text(encoding="utf-8")
    i = 0
    for line in loyalty[loyalty.index("## 2."):].splitlines():
        m = re.match(r"^\d+\.\s+(.*)$", line)
        if line.startswith("### "):
            out += ["", f"### {sec}.{line[4:]}", ""]
        elif m:
            i += 1
            n += 1
            out.append(f"- **LY-{i:02d}.** {m.group(1)}")
    sec += 1
    out += ["", f"## {sec}. Модуль «Онлайн-кредит»", ""]
    for i, (req, _prio, _src) in enumerate(FUNCTIONAL + NONFUNCTIONAL, start=1):
        n += 1
        out.append(f"- **CR-{i:02d}.** {req}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print(f"{OUT.relative_to(ROOT)}: требований — {n}")


if __name__ == "__main__":
    main()
