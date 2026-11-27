/* Проверка ТЗ — клиент: загрузка, прогресс (SSE), результат из report.json. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const STAGES = window.STAGES;
  const SEV = { critical: 3, major: 2, minor: 1 };
  const SEV_RU = { critical: "Критично", major: "Существенно", minor: "Незначительно" };
  const ASPECT_RU = { covered: "Покрыт", partial: "Частично", missing: "Отсутствует", not_applicable: "Неприменимо" };
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");

  const state = { file: null, job: null, data: null, filter: "all", query: "", views: [], lastFocus: null };

  // ------------------------------------------------------------------ утилиты

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtSize = (n) => (n < 1024 ? `${n} Б` : n < 1048576 ? `${(n / 1024).toFixed(1).replace(".", ",")} КБ` : `${(n / 1048576).toFixed(1).replace(".", ",")} МБ`);
  const plural = (n, one, few, many) => {
    const m10 = n % 10, m100 = n % 100;
    if (m10 === 1 && m100 !== 11) return one;
    if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
    return many;
  };
  const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);
  // разметка Markdown из документа (`code`, ```json) — только для показа
  const plain = (s) => String(s ?? "").replace(/```[a-z]*\s*/gi, "").replace(/`/g, "").replace(/\*\*/g, "").trim();
  const norm = (s) => String(s).replace(/\s+/g, " ").trim().toLowerCase().replace(/ё/g, "е");

  function show(id) {
    for (const s of $$(".screen")) {
      const on = s.id === id;
      s.classList.toggle("is-active", on);
      s.classList.remove("is-entering");
      if (on && !reduceMotion.matches) {
        void s.offsetWidth; // перезапуск анимации входа
        s.classList.add("is-entering");
      }
    }
    $(".bar-btn").hidden = id === "s-upload";
    document.body.classList.toggle("is-home", id === "s-upload");
    window.scrollTo({ top: 0 });
  }

  function notice(el, text) {
    el.textContent = text;
    el.hidden = !text;
  }

  // ------------------------------------------------------------------ 1. загрузка

  const drop = $("#drop");
  const input = $("#file");

  function setFile(file) {
    if (!file) return;
    const ok = /\.(pdf|docx|md|txt)$/i.test(file.name);
    notice($("#upload-error"), ok ? "" : "Поддерживаются PDF, DOCX, MD и TXT.");
    state.file = ok ? file : null;
    $(".drop-empty", drop).hidden = !!state.file;
    $(".drop-file", drop).hidden = !state.file;
    if (state.file) {
      $("#file-name").textContent = file.name;
      $("#file-size").textContent = `${fmtSize(file.size)} · заменить`;
    }
    $("#run").disabled = !state.file;
  }

  input.addEventListener("change", () => setFile(input.files[0]));
  for (const ev of ["dragenter", "dragover"]) {
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); });
  }
  for (const ev of ["dragleave", "drop"]) {
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("is-over"); });
  }
  drop.addEventListener("drop", (e) => setFile(e.dataTransfer.files[0]));
  drop.tabIndex = 0;
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
  });

  $("#run").addEventListener("click", async () => {
    if (!state.file) return;
    const body = new FormData();
    body.append("file", state.file);
    await start(fetch("/api/jobs", { method: "POST", body }), state.file.name);
  });
  $("#example").addEventListener("click", () => start(fetch("/api/example", { method: "POST" }), "requirements.md"));

  async function start(request, name) {
    notice($("#upload-error"), "");
    let resp;
    try {
      resp = await request;
    } catch {
      notice($("#upload-error"), "Сервер недоступен. Проверьте, что он запущен.");
      return;
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      notice($("#upload-error"), data.error || "Не удалось загрузить файл.");
      return;
    }
    state.job = data.id;
    beginProgress(data.name || name);
  }

  // ------------------------------------------------------------------ 2. прогресс

  let source = null;

  function setProgress(stage, frac = 0) {
    const value = Math.min(1, (stage - 1 + frac) / STAGES.length);
    $("#p-fill").style.transform = `scaleX(${value})`;
    $("#p-stage").textContent = STAGES[stage - 1];
    $("#p-step").textContent = `${stage} из ${STAGES.length}`;
  }

  function beginProgress(name) {
    $("#p-file").textContent = name;
    notice($("#progress-error"), "");
    $("#p-back").hidden = true;
    $("#p-fill").style.transition = "none";
    setProgress(1, 0);
    void $("#p-fill").offsetWidth;
    $("#p-fill").style.transition = "";
    show("s-progress");

    source?.close();
    let stage = 1;
    source = new EventSource(`/api/jobs/${state.job}/events`);
    source.onmessage = async (e) => {
      const ev = JSON.parse(e.data);
      if (ev.type === "stage") {
        stage = ev.stage;
        setProgress(stage, 0.15);
      } else if (ev.type === "batch") {
        setProgress(stage, 0.15 + 0.85 * (ev.done / ev.total));
      } else if (ev.type === "error") {
        source.close();
        notice($("#progress-error"), ev.message);
        $("#p-back").hidden = false;
      } else if (ev.type === "done") {
        source.close();
        setProgress(STAGES.length, 1);
        await loadReport();
      }
    };
    source.onerror = () => {
      if (source.readyState === EventSource.CLOSED) return;
      source.close();
      notice($("#progress-error"), "Соединение с сервером прервалось. Повторите проверку.");
      $("#p-back").hidden = false;
    };
  }

  async function loadReport() {
    const resp = await fetch(`/api/jobs/${state.job}/report`);
    if (!resp.ok) {
      notice($("#progress-error"), "Отчёт не найден. Повторите проверку.");
      $("#p-back").hidden = false;
      return;
    }
    state.data = await resp.json();
    await new Promise((r) => setTimeout(r, reduceMotion.matches ? 0 : 320)); // дать полосе дойти до конца
    renderResult();
    show("s-result");
  }

  // ------------------------------------------------------------------ 3. результат

  function verdictTone(title) {
    if (/^Не готово/.test(title)) return "fail";
    if (/доработк/.test(title)) return "warn";
    return "ok";
  }

  function buildViews(d) {
    const byReq = new Map(d.requirements.map((r) => [r.report_id, { req: r, items: [], set: [] }]));
    for (const v of d.requirement_violations) byReq.get(v.requirement_id)?.items.push(v);
    for (const v of d.set_violations) {
      for (const rid of v.related_requirement_ids || []) byReq.get(rid)?.set.push(v);
    }
    return [...byReq.values()].map((view) => {
      const all = [...view.items.filter((v) => !v.see_also), ...view.set.filter((v) => !v.see_also)];
      const max = all.reduce((m, v) => Math.max(m, SEV[v.severity] || 0), 0);
      const top = Object.keys(SEV).find((k) => SEV[k] === max) || "ok";
      return { ...view, dots: all.map((v) => v.severity).sort((a, b) => SEV[b] - SEV[a]), top };
    });
  }

  function renderResult() {
    const d = state.data;
    const s = d.summary;
    const contra = s.by_criterion["противоречие"] || 0;
    const crit = s.by_severity.critical || 0;
    const tone = verdictTone(d.verdict.title);

    $("#v-dot").className = `dot dot-lg ${tone}`;
    $("#v-title").textContent = d.verdict.title;
    const pct = s.requirements ? Math.round((100 * s.with_critical) / s.requirements) : 0;
    const parts = [];
    if (s.with_critical) {
      parts.push(`Критичные дефекты у ${s.with_critical} из ${s.requirements} ${plural(s.requirements, "требования", "требований", "требований")} (${pct}%)`);
    } else {
      parts.push("Критичных дефектов нет");
    }
    if (contra) parts.push(`${contra} ${plural(contra, "противоречие", "противоречия", "противоречий")} в наборе`);
    $("#v-reason").textContent = parts.join(", ") + ".";
    $("#v-doc").textContent = d.passport.document;

    const metrics = [
      [s.requirements, plural(s.requirements, "Требование", "Требования", "Требований")],
      [s.unique_violations, plural(s.unique_violations, "Нарушение", "Нарушения", "Нарушений")],
      [crit, plural(crit, "Критичное", "Критичных", "Критичных")],
      [contra, plural(contra, "Противоречие", "Противоречия", "Противоречий")],
    ];
    $("#metrics").innerHTML = metrics
      .map(([n, label]) => `<div class="metric"><span class="metric-value">${n}</span><span class="metric-label">${label}</span></div>`)
      .join("");

    state.views = buildViews(d);
    state.filter = "all";
    state.query = "";
    $("#q").value = "";
    renderChips();
    renderList();
    renderSet();
    renderAspects();
    renderMeta();
    selectTab("reqs", false);
  }

  function renderChips() {
    const counts = { all: state.views.length, critical: 0, major: 0, minor: 0, ok: 0 };
    for (const v of state.views) counts[v.top] += 1;
    const chips = [
      ["all", "Все"],
      ["critical", "Критично"],
      ["major", "Существенно"],
      ["minor", "Незначительно"],
      ["ok", "Без замечаний"],
    ].filter(([k]) => k === "all" || counts[k]);
    $("#chips").innerHTML = chips
      .map(([k, label]) => `<button type="button" class="chip" data-filter="${k}" aria-pressed="${state.filter === k}">${k !== "all" ? `<span class="dot ${k}"></span>` : ""}${label}<span class="count">${counts[k]}</span></button>`)
      .join("");
  }

  function renderList() {
    const q = norm(state.query);
    const rows = state.views.filter((v) => {
      if (state.filter !== "all" && v.top !== state.filter) return false;
      return !q || norm(`${v.req.report_id} ${v.req.text}`).includes(q);
    });
    $("#req-list").innerHTML = rows
      .map((v) => {
        const dots = v.dots.slice(0, 5).map((s) => `<span class="dot ${s}"></span>`).join("");
        const more = v.dots.length > 5 ? `<span class="row-more">+${v.dots.length - 5}</span>` : "";
        const label = v.dots.length ? `${v.dots.length} ${plural(v.dots.length, "нарушение", "нарушения", "нарушений")}` : "без замечаний";
        return `<li><button type="button" class="row" data-req="${esc(v.req.report_id)}"><span class="row-id">${esc(v.req.report_id)}</span><span class="row-text">${esc(plain(v.req.text))}</span><span class="row-dots" aria-label="${label}">${dots}${more}</span></button></li>`;
      })
      .join("");
    $("#req-list").hidden = !rows.length;
    $("#req-empty").hidden = !!rows.length;
  }

  $("#chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    state.filter = chip.dataset.filter;
    for (const c of $$(".chip")) c.setAttribute("aria-pressed", String(c === chip));
    renderList();
  });
  $("#q").addEventListener("input", (e) => { state.query = e.target.value; renderList(); });
  $("#req-list").addEventListener("click", (e) => {
    const row = e.target.closest("[data-req]");
    if (row) openSheet(row.dataset.req, row);
  });

  function quoteBlock(o) {
    return `<div class="quote"><button type="button" class="quote-ref" data-req="${esc(o.requirement_id)}">${esc(o.requirement_id)}</button><span class="quote-text">«${esc(plain(o.quote))}»</span></div>`;
  }

  function fixBlock(text) {
    return text ? `<div class="fix"><span class="fix-label">Как исправить</span>${esc(text)}</div>` : "";
  }

  function renderSet() {
    const d = state.data;
    const setVs = d.set_violations.filter((v) => !v.aspect && !v.see_also);
    const contra = setVs.filter((v) => v.criterion === "противоречие");
    const others = setVs.filter((v) => v.criterion !== "противоречие");
    let html = "";

    if (contra.length) {
      html += `<h2 class="group-title">Противоречия <span class="count">${contra.length}</span></h2>`;
      html += contra
        .map((v) => {
          const occ = v.occurrences?.length ? v.occurrences : [{ requirement_id: v.requirement_id || "", quote: v.quote }];
          const many = occ.length > 2;
          const quotes = occ.map(quoteBlock).join(`<span class="pair-sep" aria-hidden="true">↔</span>`);
          const expl = v.explanation.replace(/^Противоречие между [^:]+:\s*/, "");
          return `<article class="card pair"><div class="pair-head"><span class="dot ${v.severity}"></span>${esc(v.id)}</div><div class="pair-quotes${many ? " is-many" : ""}">${quotes}</div><p class="pair-expl">${esc(expl)}</p>${fixBlock(v.fix_suggestion)}</article>`;
        })
        .join("");
    }

    const groups = new Map();
    for (const v of others) {
      const key = v.criterion;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(v);
    }
    for (const [crit, items] of groups) {
      html += `<h2 class="group-title">${esc(cap(crit))} <span class="count">${items.length}</span></h2><div class="card">`;
      html += items
        .map((v) => {
          const refs = (v.related_requirement_ids || []).map((r) => `<button type="button" class="quote-ref" data-req="${esc(r)}">${esc(r)}</button>`).join(" ");
          return `<div class="item"><div class="item-head"><span class="dot ${v.severity}"></span>${esc(v.id)}${refs ? `<span class="item-refs">&nbsp;${refs}</span>` : ""}</div><p class="item-sub">${esc(v.explanation)}</p>${v.quote ? `<p class="item-quote">«${esc(plain(v.quote))}»</p>` : ""}</div>`;
        })
        .join("");
      html += `</div>`;
    }
    $("#tab-set").innerHTML = html || `<p class="empty muted">Нарушений уровня набора нет</p>`;
  }

  $("#tab-set").addEventListener("click", (e) => {
    const ref = e.target.closest("[data-req]");
    if (ref) openSheet(ref.dataset.req, ref);
  });

  function renderAspects() {
    const items = state.data.completeness || [];
    if (!items.length) {
      $("#tab-aspects").innerHTML = `<p class="empty muted">Проверка полноты не выполнялась</p>`;
      return;
    }
    const order = { missing: 0, partial: 1, covered: 2, not_applicable: 3 };
    const sorted = [...items].sort((a, b) => order[a.status] - order[b.status]);
    $("#tab-aspects").innerHTML = `<div class="card">${sorted
      .map((a) => {
        const note = a.status === "not_applicable" ? a.not_applicable_reason : a.status !== "covered" ? (a.missing_items || []).join("; ") : "";
        return `<div class="aspect${a.status === "not_applicable" ? " is-na" : ""}"><span class="aspect-name">${esc(a.name)}</span><span class="aspect-status"><span class="dot ${a.status}"></span>${ASPECT_RU[a.status] || a.status}</span>${note ? `<span class="aspect-note">${esc(cap(note))}</span>` : ""}</div>`;
      })
      .join("")}</div>`;
  }

  function renderMeta() {
    const p = state.data.passport;
    const actual = (p.models_seen && p.models_seen.length ? p.models_seen : p.llm?.cached_models) || [];
    const model = actual.length && actual.join(", ") !== p.requested_model ? `${p.requested_model} → ${actual.join(", ")}` : p.requested_model;
    const dur = `${String(p.duration_s).replace(".", ",")} с`;
    const rows = [["Модель", model], ["Версия", p.agent_version], ["Время", dur]];
    $("#meta").innerHTML = rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("");
    for (const fmt of ["md", "html", "json"]) $(`#dl-${fmt}`).href = `/api/jobs/${state.job}/download/${fmt}`;
  }

  // ------------------------------------------------------------------ переключатель разделов

  const tabs = $("#tabs");
  function selectTab(name, focus = true) {
    const btns = $$("[data-tab]", tabs);
    const idx = btns.findIndex((b) => b.dataset.tab === name);
    btns.forEach((b, i) => {
      b.setAttribute("aria-selected", String(i === idx));
      b.tabIndex = i === idx ? 0 : -1;
    });
    $(".segmented-thumb", tabs).style.transform = `translateX(${idx * 100}%)`;
    for (const p of $$(".panel")) p.classList.toggle("is-active", p.id === `tab-${name}`);
    if (focus) btns[idx].focus();
  }
  tabs.addEventListener("click", (e) => {
    const b = e.target.closest("[data-tab]");
    if (b) selectTab(b.dataset.tab, false);
  });
  tabs.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const btns = $$("[data-tab]", tabs);
    const i = btns.findIndex((b) => b.getAttribute("aria-selected") === "true");
    const next = btns[(i + (e.key === "ArrowRight" ? 1 : btns.length - 1)) % btns.length];
    selectTab(next.dataset.tab);
  });

  // ------------------------------------------------------------------ боковая панель

  const sheet = $("#sheet");
  const scrim = $("#scrim");

  function highlight(text, quotes) {
    // позиции цитат в тексте требования (без учёта регистра и пробелов), пересечения объединяются
    const ranges = [];
    const lower = text.toLowerCase().replace(/ё/g, "е");
    for (const q of quotes) {
      const needle = String(q || "").trim().toLowerCase().replace(/ё/g, "е");
      if (needle.length < 3) continue;
      const at = lower.indexOf(needle);
      if (at >= 0) ranges.push([at, at + needle.length]);
    }
    ranges.sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const r of ranges) {
      const last = merged[merged.length - 1];
      if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
      else merged.push([...r]);
    }
    let out = "", pos = 0;
    for (const [a, b] of merged) {
      out += esc(text.slice(pos, a)) + `<mark>${esc(text.slice(a, b))}</mark>`;
      pos = b;
    }
    return out + esc(text.slice(pos));
  }

  function violationBlock(v, rid) {
    const ownQuote = v.occurrences?.find((o) => o.requirement_id === rid)?.quote || v.quote;
    const isSet = !v.requirement_id;
    const title = isSet ? `${cap(v.criterion)} · ${v.id}` : cap(v.criterion);
    const expl = v.explanation;
    const see = v.see_also ? `<p class="v-see">См. ${esc(v.see_also)}</p>` : "";
    return `<section class="v"><div class="v-head"><span class="dot ${v.severity}"></span>${esc(title)}<span class="sev">${SEV_RU[v.severity] || ""}</span></div><p class="v-ref">${esc(v.standard_ref)}</p>${ownQuote ? `<p class="v-quote">«${esc(plain(ownQuote))}»</p>` : ""}<p class="v-expl">${esc(expl)}</p>${see}${fixBlock(v.fix_suggestion)}</section>`;
  }

  function openSheet(rid, trigger) {
    const view = state.views.find((v) => v.req.report_id === rid);
    if (!view) return;
    const r = view.req;
    state.lastFocus = trigger || document.activeElement;
    $("#sh-id").textContent = r.report_id;
    $("#sh-sec").textContent = [r.section, r.page ? `стр. ${r.page}` : "", r.doc_id && r.doc_id !== "—" && r.doc_id !== r.report_id ? `ID в документе ${r.doc_id}` : ""].filter(Boolean).join(" · ");
    const items = [...view.items].sort((a, b) => SEV[b.severity] - SEV[a.severity]);
    const sets = view.set.filter((v) => !v.aspect);
    const quotes = [
      ...items.map((v) => v.quote),
      ...sets.map((v) => v.occurrences?.find((o) => o.requirement_id === rid)?.quote),
    ];
    const attrs = Object.entries(r.attributes || {}).map(([k, v]) => `<span><b>${esc(k)}</b> ${esc(v)}</span>`).join("");
    let body = `<p class="req-text">${highlight(plain(r.text), quotes.map(plain))}</p>`;
    if (attrs) body += `<p class="attrs">${attrs}</p>`;
    if (!items.length && !sets.length) body += `<p class="ok-note"><span class="dot ok"></span>Замечаний нет</p>`;
    body += items.map((v) => violationBlock(v, rid)).join("");
    body += sets.map((v) => violationBlock(v, rid)).join("");
    $("#sh-body").innerHTML = body;
    $("#sh-body").scrollTop = 0;

    sheet.hidden = false;
    scrim.hidden = false;
    void sheet.offsetWidth;
    sheet.classList.add("is-open");
    scrim.classList.add("is-open");
    document.body.style.overflow = "hidden";
    $("#sh-close").focus({ preventScroll: true });
  }

  function closeSheet() {
    if (sheet.hidden) return;
    sheet.classList.remove("is-open");
    scrim.classList.remove("is-open");
    document.body.style.overflow = "";
    const done = () => { sheet.hidden = true; scrim.hidden = true; };
    if (reduceMotion.matches) done();
    else setTimeout(done, 300);
    state.lastFocus?.focus?.({ preventScroll: true });
  }

  $("#sh-close").addEventListener("click", closeSheet);
  scrim.addEventListener("click", closeSheet);
  $("#sh-body").addEventListener("click", (e) => {
    const ref = e.target.closest("[data-req]");
    if (ref && ref.dataset.req) openSheet(ref.dataset.req, state.lastFocus);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeSheet();
    if (e.key === "Tab" && !sheet.hidden) {
      const f = $$("button, [href], input", sheet).filter((el) => !el.disabled && el.offsetParent);
      if (!f.length) return;
      const [first, last] = [f[0], f[f.length - 1]];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });

  // ------------------------------------------------------------------ новая проверка

  for (const el of $$("[data-action='home']")) {
    el.addEventListener("click", (e) => {
      e.preventDefault();
      source?.close();
      closeSheet();
      input.value = "";
      setFile(null);
      state.file = null;
      $(".drop-empty", drop).hidden = false;
      $(".drop-file", drop).hidden = true;
      $("#run").disabled = true;
      notice($("#upload-error"), "");
      show("s-upload");
    });
  }

  // отладка/скриншоты: ?job=<id> открывает готовый результат
  const params = new URLSearchParams(location.search);
  if (params.get("job")) {
    state.job = params.get("job");
    loadReport().catch(() => {});
  }
})();
