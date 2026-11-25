# Валидатор ТЗ

AI-агент статической проверки качества документа требований (ТЗ) по
ISO/IEC/IEEE 29148:2018 (п.5.2.5, 5.2.6) и IEEE Std 830-1998 (п.4.3).
Находит неоднозначность, непроверяемость, противоречия, неполноту и лишние проектные решения;
каждое замечание подкреплено цитатой и местом в документе.

> Статус: каркас проекта, пайплайн в разработке.

## Требования
- Python 3.11+
- Ключ API одной из LLM: DeepSeek (по умолчанию) или Google Gemini.

## Установка
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

## Ключ LLM
1. Получите ключ:
   - **DeepSeek** — зарегистрируйтесь на https://platform.deepseek.com, раздел *API keys* → *Create new API key*;
   - **Gemini** — https://aistudio.google.com/apikey → *Create API key*.
2. Скопируйте `.env.example` в `.env` (в корне проекта) и впишите ключ:
   - для DeepSeek — в `OPENAI_COMPAT_API_KEY`;
   - для Gemini — в `GEMINI_API_KEY`, а также `LLM_PROVIDER=gemini` и `LLM_MODEL=gemini-2.5-flash`.

Файл `.env` в git не попадает. Никогда не коммитьте ключи.

## Запуск
```bash
python -m validator <путь_к_ТЗ> <путь_к_отчёту>
# пример:
python -m validator tests/fixtures/sample.pdf output/report.md
```
Поддерживаемые форматы входа: PDF, DOCX, MD, TXT.

## Где отчёт
В файле, переданном вторым аргументом (например, `output/report.md`). Отчёт на русском и содержит:
паспорт запуска, таблицу разбиения, проверку каждого требования, проверку набора, сводку и заключение.
