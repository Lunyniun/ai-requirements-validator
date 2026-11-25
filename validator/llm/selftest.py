"""Проверка связи с LLM: python -m validator.llm.selftest [--cache]

Делает один вызов (по умолчанию в обход кэша), печатает ответ, модель и счётчики.
"""

from __future__ import annotations

import argparse
import json
import sys

from pydantic import BaseModel, Field

from ..config import ConfigError, load_settings
from . import LLMAuthError, LLMError, LLMPaymentError, get_client


class SelfTestAnswer(BaseModel):
    status: str = Field(..., description="Строка 'ok', если ты работаешь")
    language: str = Field(..., description="Язык, на котором ты отвечаешь")
    example_requirement: str = Field(
        ..., description="Пример одного хорошо сформулированного проверяемого требования на русском"
    )


SYSTEM = "Ты — эксперт по инженерии требований (ISO/IEC/IEEE 29148). Отвечай на русском."
USER = (
    "Это проверка связи. Верни status='ok', укажи язык ответа и приведи один пример "
    "проверяемого требования к банковскому мобильному приложению."
)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m validator.llm.selftest")
    parser.add_argument("--cache", action="store_true", help="разрешить ответ из кэша")
    args = parser.parse_args()

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    client = get_client(settings, use_cache=args.cache)
    print(f"Провайдер: {settings.provider}, модель (запрошена): {settings.model}")

    try:
        answer = client.generate_json(SYSTEM, USER, SelfTestAnswer)
    except LLMPaymentError as exc:
        print(f"ОШИБКА 402: недостаточно средств на балансе провайдера. {exc}", file=sys.stderr)
        return 4
    except LLMAuthError as exc:
        print(f"ОШИБКА авторизации: проверьте ключ в .env. {exc}", file=sys.stderr)
        return 5
    except LLMError as exc:
        print(f"ОШИБКА LLM: {exc}", file=sys.stderr)
        return 6

    print("Ответ:")
    print(json.dumps(answer, ensure_ascii=False, indent=2))
    print(f"Модель (по ответу API): {', '.join(client.stats.models_seen) or '(из кэша)'}")
    print(f"Статистика: {json.dumps(client.stats.as_dict(), ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
