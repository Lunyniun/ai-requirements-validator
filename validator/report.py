"""Сборка отчёта кодом (jinja2), а не LLM: все подсчёты, сводка и вердикт — детерминированно.

write(result, output, html=False) пишет:
  <output>            — отчёт Markdown (templates/report.md.j2), читается на GitHub (якоря на требования и S-xx);
  <output>.json       — сырые данные (рядом, то же имя с расширением .json);
  <output>.html       — при html=True: тот же Markdown, отрендеренный в HTML с простым CSS (печать в PDF).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import markdown as md_lib
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .criteria import CRITERIA, SEVERITY_RANK
from .llm.base import TEMPERATURE
from .models import NO_DOC_ID, Requirement, Violation
from .pipeline import AnalysisResult
from .segmenter import ID_CORE

TEMPLATES_DIR = Path(__file__).parent / "templates"

VERDICT_NOT_READY = "Не готово к разработке"
VERDICT_WITH_FIXES = "Готово с обязательными доработками"
VERDICT_READY = "Готово"
CRITICAL_SHARE_LIMIT = 0.20  # доля требований с critical, выше которой — «Не готово»

SEVERITY_RU = {"critical": "критично", "major": "существенно", "minor": "незначительно"}
SEVERITY_ICON = {"critical": "🔴", "major": "🟠", "minor": "🟡"}
STATUS_ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
STATUS_RU = {"ok": "нет замечаний", "warn": "есть замечания (major/minor)", "fail": "есть критичные дефекты"}
ASPECT_RU = {"covered": "✅ покрыт", "partial": "⚠️ частично", "missing": "❌ отсутствует",
             "not_applicable": "◻️ неприменимо"}
SOURCE_RU = {"rule": "правило", "llm": "LLM", "rule+llm": "правило + LLM"}
PAIR_CRITERIA = {"противоречие", "дублирование", "несогласованность терминологии"}

SET_GROUPS = [
    ("contradictions", "Противоречия", "ISO/IEC/IEEE 29148 п.5.2.6 Consistent; IEEE 830 п.4.3.4"),
    ("terminology", "Терминология", "ISO/IEC/IEEE 29148 п.5.2.6 Comprehensible; IEEE 830 п.4.3.4"),
    ("duplicates", "Дубликаты и пересечения", "IEEE 830 п.4.3.7 Modifiable"),
    ("completeness", "Полнота", "ISO/IEC/IEEE 29148 п.5.2.6 Complete, п.9.6; IEEE 830 п.4.3.3"),
    ("structure", "Структура: идентификаторы, ранжирование, ссылки, TBD", "IEEE 830 п.4.3.5, 4.3.8; ISO 29148 п.5.2.6"),
]


# ---------------------------------------------------------------- вспомогательное


def anchor(rid: str) -> str:
    """Якорь требования/нарушения: FR-01 → req-fr-01, S-04 → s-04."""
    slug = re.sub(r"[^\w]+", "-", rid.lower()).strip("-")
    return slug if re.fullmatch(r"s-\d+", slug) else f"req-{slug}"


def cell(text: Any) -> str:
    """Безопасное содержимое ячейки Markdown-таблицы."""
    s = "" if text is None else str(text)
    return re.sub(r"\s+", " ", s).replace("|", "\\|").strip()


def short(text: str, n: int = 15) -> str:
    words = text.split()
    return " ".join(words[:n]) + (" …" if len(words) > n else "")


def human_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ"):
        if n < 1024 or unit == "МБ":
            return f"{n} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return str(n)


def _plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


@dataclass
class ReqView:
    req: Requirement
    anchor: str
    status: str  # ok | warn | fail
    violations: list[Violation]
    set_refs: list[Violation]  # нарушения набора (пары/терминология), затрагивающие требование

    @property
    def label(self) -> str:
        r = self.req
        return r.report_id if r.doc_id == NO_DOC_ID or r.doc_id == r.report_id else f"{r.report_id} ({r.doc_id})"


@dataclass
class Fix:
    severity: str
    title: str
    target: str  # ссылки на требования/S-xx
    action: str
    affected: int


@dataclass
class Summary:
    total: int
    ok: int
    with_issues: int
    with_critical: int
    unique: list[Violation]
    by_severity: dict[str, int]
    by_criterion: list[tuple[str, dict[str, int], int]]
    unverifiable: list[Violation]
    contradictory: list[Violation]
    incomplete: list[Violation]
    other_critical: list[Violation]
    linked: int  # не учитываются отдельно (see_also)


@dataclass
class Verdict:
    title: str
    icon: str
    reasons: list[str] = field(default_factory=list)
    testing: str = ""


# ---------------------------------------------------------------- вычисления


def _affected(v: Violation) -> list[str]:
    return v.related_requirement_ids or ([v.requirement_id] if v.requirement_id else [])


def requirement_views(res: AnalysisResult) -> list[ReqView]:
    views = []
    for r in res.seg.requirements:
        own = [v for v in res.req_violations if v.requirement_id == r.report_id]
        linked = {v.see_also for v in own if v.see_also}
        refs = [v for v in res.set_violations
                if v.criterion in PAIR_CRITERIA and r.report_id in v.related_requirement_ids and v.id not in linked]
        sev = {v.severity for v in own + refs}
        status = "fail" if "critical" in sev else "warn" if sev else "ok"
        views.append(ReqView(r, anchor(r.report_id), status, own, refs))
    return views


def summarize(res: AnalysisResult, views: list[ReqView]) -> Summary:
    unique = [v for v in res.req_violations + res.set_violations if not v.see_also]
    by_sev = Counter(v.severity for v in unique)
    crit_rows = []
    for c in CRITERIA:
        vs = [v for v in unique if v.criterion == c]
        if vs:
            cnt = Counter(v.severity for v in vs)
            crit_rows.append((c, {s: cnt.get(s, 0) for s in ("critical", "major", "minor")}, len(vs)))
    crit_rows.sort(key=lambda x: (-x[1]["critical"], -x[2]))
    critical = [v for v in unique if v.severity == "critical"]  # дефект, учтённый в S-xx, — один раз, через S-xx
    return Summary(
        total=len(views),
        ok=sum(1 for v in views if v.status == "ok"),
        with_issues=sum(1 for v in views if v.status != "ok"),
        with_critical=sum(1 for v in views if v.status == "fail"),
        unique=unique,
        by_severity={s: by_sev.get(s, 0) for s in ("critical", "major", "minor")},
        by_criterion=crit_rows,
        unverifiable=[v for v in critical if v.criterion == "непроверяемость"],
        contradictory=[v for v in critical if v.criterion == "противоречие"],
        incomplete=[v for v in critical if v.criterion == "неполнота"],
        other_critical=[v for v in critical if v.criterion not in {"непроверяемость", "противоречие", "неполнота"}],
        linked=sum(1 for v in res.req_violations + res.set_violations if v.see_also),
    )


def verdict(summary: Summary) -> Verdict:
    """Правило вердикта (см. CLAUDE.md):
    есть противоречия или доля требований с critical > 20% → «Не готово к разработке»;
    есть critical, но меньше → «Готово с обязательными доработками»; нет critical → «Готово»."""
    n_contra = sum(1 for v in summary.unique if v.criterion == "противоречие")
    share = summary.with_critical / summary.total if summary.total else 0.0
    n_crit = summary.by_severity["critical"]
    pct = f"{share:.0%}"
    reasons = [
        f"Требований с критичными дефектами: {summary.with_critical} из {summary.total} ({pct}; порог — "
        f"{CRITICAL_SHARE_LIMIT:.0%}).",
        f"Противоречий: {n_contra}. Уникальных нарушений: {len(summary.unique)}, из них критичных: {n_crit}.",
    ]
    if n_contra or share > CRITICAL_SHARE_LIMIT:
        why = []
        if n_contra:
            why.append(f"в наборе есть противоречия ({n_contra}) — по ним невозможно реализовать оба требования")
        if share > CRITICAL_SHARE_LIMIT:
            why.append(f"доля требований с критичными дефектами {pct} превышает {CRITICAL_SHARE_LIMIT:.0%}")
        reasons.insert(0, "Основание: " + "; ".join(why) + ".")
        v = Verdict(VERDICT_NOT_READY, "❌", reasons)
    elif n_crit:
        reasons.insert(0, "Основание: противоречий нет, критичные дефекты есть, но их доля не превышает порог.")
        v = Verdict(VERDICT_WITH_FIXES, "⚠️", reasons)
    else:
        reasons.insert(0, "Основание: критичных дефектов и противоречий нет.")
        v = Verdict(VERDICT_READY, "✅", reasons)
    ok_for_test = summary.total - summary.with_critical
    v.testing = (f"Тест-дизайн можно начинать для {ok_for_test} из {summary.total} требований без критичных дефектов; "
                 f"остальные {summary.with_critical} — после исправления.") if summary.with_critical else \
        "Тест-дизайн можно начинать для всех требований."
    return v


def top_fixes(res: AnalysisResult, summary: Summary, limit: int = 10) -> list[Fix]:
    """Исправления, сгруппированные по месту (требование или S-xx): сначала critical, затем по числу
    затронутых требований, затем по порядку в документе. Действие — рекомендация самого серьёзного
    нарушения группы (предпочтительно от LLM: она конкретнее шаблонной рекомендации правила)."""
    order = {r.report_id: i for i, r in enumerate(res.seg.requirements)}

    def pos(v: Violation) -> int:
        return min((order.get(i, 10**6) for i in _affected(v)), default=10**6)

    groups: dict[str, list[Violation]] = {}
    for v in summary.unique:
        groups.setdefault(v.id or v.requirement_id or "?", []).append(v)

    def best(vs: list[Violation]) -> Violation:
        return max(vs, key=lambda v: (SEVERITY_RANK[v.severity], v.source != "rule", len(v.fix_suggestion)))

    ranked = sorted(groups.values(), key=lambda vs: (-max(SEVERITY_RANK[v.severity] for v in vs),
                                                     -max(len(_affected(v)) for v in vs), min(pos(v) for v in vs)))
    fixes = []
    for vs in ranked[:limit]:
        b = best(vs)
        crits = list(dict.fromkeys(v.criterion for v in sorted(vs, key=lambda v: -SEVERITY_RANK[v.severity])))
        title = ", ".join(crits) + (f": {b.aspect}" if b.aspect else "")
        if b.id:
            target = f"[{b.id}](#{anchor(b.id)})"
            ids = _affected(b)
            target += (" — " + ", ".join(f"[{i}](#{anchor(i)})" for i in ids)) if ids else f" — {b.location}"
        else:
            target = f"[{b.requirement_id}](#{anchor(b.requirement_id)})"
        fixes.append(Fix(b.severity, title, target, b.fix_suggestion, max(len(_affected(v)) for v in vs)))
    return fixes


def passport(res: AnalysisResult) -> list[tuple[str, str]]:
    st = res.llm_stats
    if st.models_seen:
        actual = ", ".join(st.models_seen)
        if st.cache_hits:
            actual += " (часть ответов — из кэша)"
    elif st.cached_models:
        actual = f"{', '.join(st.cached_models)} — из кэша (все ответы сохранены ранее, API не вызывался)"
    elif st.cache_hits:
        actual = "из кэша (все ответы взяты из кэша, API не вызывался)"
    else:
        actual = "—"
    doc = res.doc
    pages = str(len(doc.pages)) if doc.has_pages else f"— (формат {doc.format.upper()} без страниц)"
    return [
        ("Документ", f"`{doc.name}`"),
        ("Размер", f"{human_size(res.file_size)} ({res.file_size} байт)"),
        ("Страниц", pages),
        ("SHA-256 (первые 12)", f"`{res.sha256[:12]}`"),
        ("Дата и время проверки", _when(res)),
        ("Провайдер LLM", provider_label(res.provider, res.requested_model)),
        ("Запрошенная модель", f"`{res.requested_model}`"),
        ("Фактическая модель (ответ API)", actual),
        ("Температура", str(TEMPERATURE)),
        ("Версия агента", f"`{res.agent_version}`"),
        ("Вызовов LLM (API / из кэша)", f"{st.calls} / {st.cache_hits}"),
        ("Повторов запросов", str(st.retries + res.single_stats.quote_retries + res.set_stats.quote_retries)),
        ("Токенов (вход / выход / всего)", f"{st.prompt_tokens} / {st.completion_tokens} / {st.total_tokens}"),
        ("Отброшено неподтверждённых цитат", str(res.dropped_quotes)),
        ("Метод разбиения", {"regex": "по идентификаторам в документе", "table": "по таблице требований",
                             "llm": "LLM (ID в документе нет)",
                             "modal": "по модальным глаголам (без LLM)",
                             "mixed": "по идентификаторам + LLM для разделов без ID"}[res.seg.method]),
        ("Время работы", f"{res.duration_s:.1f} с"),
    ] + ([("Настройки пользователя", "; ".join(res.user_notes))] if res.user_notes else [])


def provider_label(provider: str, model: str) -> str:
    """Понятное имя провайдера: openai_compat + deepseek-* → «DeepSeek (OpenAI-совместимый API)»."""
    if provider == "gemini":
        return "Google Gemini"
    if provider == "openai_compat":
        name = "DeepSeek" if model.lower().startswith("deepseek") else "OpenAI-совместимый провайдер"
        return f"{name} (OpenAI-совместимый API)"
    return provider


def _when(res: AnalysisResult) -> str:
    off = res.started_at.strftime("%z")
    tz = f" (UTC{off[:3]}:{off[3:]})" if off else ""
    return res.started_at.strftime("%d.%m.%Y %H:%M:%S") + tz


def link_refs(text: str, known: set[str]) -> str:
    """S-xx и ID требований в тексте → ссылки на якоря отчёта."""
    def repl(m: re.Match) -> str:
        t = m.group(0)
        return f"[{t}](#{anchor(t)})" if t in known else t
    return re.sub(rf"(?<![\w\[#.-])(S-\d{{2}}|{ID_CORE}|R-\d{{3}})(?![\w\]-])", repl, text)


def build_context(res: AnalysisResult) -> dict[str, Any]:
    views = requirement_views(res)
    summary = summarize(res, views)
    groups: dict[str, list[Violation]] = {k: [] for k, _, _ in SET_GROUPS}
    for v in res.set_violations:
        if v.criterion == "противоречие":
            groups["contradictions"].append(v)
        elif v.criterion == "несогласованность терминологии":
            groups["terminology"].append(v)
        elif v.criterion == "дублирование":
            groups["duplicates"].append(v)
        elif v.aspect:
            groups["completeness"].append(v)
        else:
            groups["structure"].append(v)
    known = {r.report_id for r in res.seg.requirements} | {v.id for v in res.set_violations if v.id}
    return {
        "res": res,
        "doc": res.doc,
        "seg": res.seg,
        "passport": passport(res),
        "views": views,
        "summary": summary,
        "verdict": verdict(summary),
        "fixes": top_fixes(res, summary),
        "set_groups": [(k, title, ref, groups[k]) for k, title, ref in SET_GROUPS],
        "aspects": res.aspects,
        "known": known,
        "has_doc_ids": any(r.doc_id != NO_DOC_ID for r in res.seg.requirements),
        "SEVERITY_RU": SEVERITY_RU,
        "SEVERITY_ICON": SEVERITY_ICON,
        "STATUS_ICON": STATUS_ICON,
        "STATUS_RU": STATUS_RU,
        "ASPECT_RU": ASPECT_RU,
        "SOURCE_RU": SOURCE_RU,
        "plural": _plural,
    }


# ---------------------------------------------------------------- рендер и запись


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), trim_blocks=True, lstrip_blocks=True,
                      undefined=StrictUndefined, keep_trailing_newline=True)
    env.filters["cell"] = cell
    env.filters["short"] = short
    env.filters["anchor"] = anchor
    env.globals["link_refs"] = link_refs
    return env


def render_markdown(res: AnalysisResult) -> str:
    text = _env().get_template("report.md.j2").render(**build_context(res))
    return re.sub(r"\n{3,}", "\n\n", text)


def render_html(md_text: str, title: str) -> str:
    body = md_lib.markdown(md_text, extensions=["tables", "sane_lists"], output_format="html")
    css = (TEMPLATES_DIR / "report.css").read_text(encoding="utf-8")
    return _env().get_template("report.html.j2").render(title=title, body=body, css=css)


def to_json(res: AnalysisResult) -> dict[str, Any]:
    views = requirement_views(res)
    summary = summarize(res, views)
    vd = verdict(summary)
    st = res.llm_stats
    return {
        "passport": {
            "document": res.doc.name, "path": str(res.path), "format": res.doc.format, "size_bytes": res.file_size,
            "pages": len(res.doc.pages) if res.doc.has_pages else None, "sha256": res.sha256,
            "run_at": res.started_at.isoformat(), "provider": res.provider, "requested_model": res.requested_model,
            "temperature": TEMPERATURE,
            "models_seen": st.models_seen, "agent_version": res.agent_version, "duration_s": round(res.duration_s, 2),
            "llm": st.as_dict(), "dropped_quotes": res.dropped_quotes, "segmentation_method": res.seg.method,
            "user_notes": res.user_notes,
        },
        "sections": [s.model_dump(mode="json") for s in res.seg.sections],
        "requirements": [{**v.req.model_dump(mode="json"), "status": v.status} for v in views],
        "requirement_violations": [v.model_dump(mode="json") for v in res.req_violations],
        "set_violations": [v.model_dump(mode="json") for v in res.set_violations],
        "completeness": [{"id": a.id, "name": a.name, "status": a.status, "missing_items": a.missing_items,
                          "not_applicable_reason": a.reason or None, "violation": a.violation.id if a.violation else None} for a in res.aspects],
        "summary": {
            "requirements": summary.total, "without_issues": summary.ok, "with_issues": summary.with_issues,
            "with_critical": summary.with_critical, "unique_violations": len(summary.unique),
            "by_severity": summary.by_severity,
            "by_criterion": {c: n for c, _, n in summary.by_criterion}, "linked_see_also": summary.linked,
        },
        "verdict": {"title": vd.title, "reasons": vd.reasons, "testing": vd.testing},
        "log": res.log,
    }


@dataclass
class Written:
    markdown: Path
    json: Path
    html: Optional[Path] = None


def write(res: AnalysisResult, output: Path, html: bool = False) -> Written:
    output.parent.mkdir(parents=True, exist_ok=True)
    md_text = render_markdown(res)
    # всегда LF: отчёт, воспроизведённый с --replay, совпадает с examples/ байт в байт на любой ОС
    output.write_text(md_text, encoding="utf-8", newline="\n")
    json_path = output.with_suffix(".json")
    if json_path == output:
        json_path = output.with_name(output.name + ".json")
    json_path.write_text(json.dumps(to_json(res), ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    out = Written(output, json_path)
    if html:
        html_path = output.with_suffix(".html")
        if html_path == output:
            html_path = output.with_name(output.name + ".html")
        html_path.write_text(render_html(md_text, f"Отчёт о проверке ТЗ — {res.doc.name}"), encoding="utf-8",
                             newline="\n")
        out.html = html_path
    return out
