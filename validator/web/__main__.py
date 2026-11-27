"""Запуск веб-интерфейса: python -m validator.web [--host 127.0.0.1] [--port 8000]"""

from __future__ import annotations

import argparse

import uvicorn

from .app import create_app


def main() -> None:
    p = argparse.ArgumentParser(description="Веб-интерфейс проверки ТЗ")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    print(f"Проверка ТЗ: http://localhost:{args.port}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
