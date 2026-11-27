/* Проверка ТЗ — клиент: загрузка, живой прогресс (SSE), результат из report.json и document.json. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const STAGES = window.STAGES;
  const SEV = { critical: 3, major: 2, minor: 1 };
  const SEV_RU = { critical: "Критично", major: "Существенно", minor: "Незначительно" };
  const ASPECT_RU = { covered: "Покрыт", partial: "Частично", missing: "Отсутствует", not_applicable: "Неприменимо" };
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const SVG = "http://www.w3.org/2000/svg";

  const state = {
    file: null, job: null, data: null, doc: null, views: [],
    filter: "all", query: "", section: null, tab: "reqs", lastFocus: null,
    skip: new Set(), full: null, viewAvailable: false, openReq: null,
    view: { hide_criteria: [], min_severity: "minor", dismissed: [] },
  };
  const SET_CHECKS = [["pairs", "Противоречия и дубликаты"], ["terminology", "Терминология"], ["completeness", "Полнота по чек-листу"]];
  const MIN_SEV = [["minor", "Все"], ["major", "Существенные+"], ["critical", "Критичные"]];
  // ключ нарушения — как на сервере (web/view.py: violation_key)
  const vkey = (v) => (!v.requirement_id && v.id ? v.id : `${v.requirement_id}|${v.criterion}|${v.quote}`);
  const viewIsDefault = () => !state.view.hide_criteria.length && state.view.min_severity === "minor" && !state.view.dismissed.length;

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
  // разметка Markdown из документа (`code`, ```json, **жирный**) — только для показа
  const plain = (s) => String(s ?? "").replace(/```[a-z]*\s*/gi, "").replace(/`/g, "").replace(/\*\*/g, "").trim();
  const norm = (s) => String(s).replace(/\s+/g, " ").trim().toLowerCase().replace(/ё/g, "е");
  const sleep = (ms) => new Promise((r) => setTimeout(r, reduceMotion.matches ? 0 : ms));

  function show(id) {
    for (const s of $$(".screen")) {
      const on = s.id === id;
      s.classList.toggle("is-active", on);
      s.classList.remove("is-entering");
      if (on && !reduceMotion.matches) {
        void s.offsetWidth;
        s.classList.add("is-entering");
      }
    }
    $(".bar-btn").hidden = id === "s-upload";
    document.body.classList.toggle("is-home", id === "s-upload");
    document.body.classList.toggle("is-progress", id === "s-progress");
    updateGear();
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
    const ok = !!file && /\.(pdf|docx|md|txt)$/i.test(file.name);
    notice($("#upload-error"), file && !ok ? "Поддерживаются PDF, DOCX, MD и TXT." : "");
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
  for (const ev of ["dragenter", "dragover"]) drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); });
  for (const ev of ["dragleave", "drop"]) drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("is-over"); });
  drop.addEventListener("drop", (e) => setFile(e.dataTransfer.files[0]));
  drop.tabIndex = 0;
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
  });

  $("#run").addEventListener("click", () => {
    if (!state.file) return;
    const body = new FormData();
    body.append("file", state.file);
    body.append("skip", [...state.skip].join(","));
    start(fetch("/api/jobs", { method: "POST", body }), state.file.name);
  });
  $("#example").addEventListener("click", () => start(fetch("/api/example", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ skip: [...state.skip].join(",") }),
  }), "requirements.md"));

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

  // ------------------------------------------------------------------ 2. живой прогресс

  let source = null;
  const live = { stage: 1, queue: [], rows: new Map(), pending: new Map(), found: 0, timer: null, total: 0 };

  function setProgress(stage, frac = 0) {
    const value = Math.min(1, (stage - 1 + frac) / STAGES.length);
    $("#p-fill").style.transform = `scaleX(${value})`;
    for (const li of $$(".step")) {
      const n = Number(li.dataset.step);
      li.classList.toggle("is-done", n < stage || (n === stage && frac >= 1));
      li.classList.toggle("is-active", n === stage && frac < 1);
    }
  }

  function addDots(row, sevs) {
    const box = $(".f-dots", row);
    for (const s of [...sevs].sort((a, b) => SEV[b] - SEV[a])) {
      if (box.children.length >= 5) break;
      const d = document.createElement("span");
      d.className = `dot ${s}`;
      box.append(d);
    }
  }

  function pumpFeed() {
    if (live.timer || !live.queue.length) return;
    const step = () => {
      const item = live.queue.shift();
      if (!item) { live.timer = null; return; }
      const li = document.createElement("li");
      li.innerHTML = `<span class="f-id">${esc(item.id)}</span><span class="f-text">${esc(plain(item.text))}</span><span class="f-dots"></span>`;
      const feed = $("#feed");
      feed.append(li);
      while (feed.children.length > 40) feed.firstElementChild.remove();
      live.rows.set(item.id, li);
      if (live.pending.has(item.id)) { addDots(li, live.pending.get(item.id)); live.pending.delete(item.id); }
      $("#c-reqs").textContent = String(live.rows.size);
      live.timer = setTimeout(step, reduceMotion.matches ? 0 : Math.max(18, Math.min(60, 1800 / Math.max(1, live.total))));
    };
    step();
  }

  function onFound(byReq) {
    for (const [rid, sevs] of Object.entries(byReq)) {
      live.found += sevs.length;
      const row = live.rows.get(rid);
      if (row) addDots(row, sevs);
      else live.pending.set(rid, [...(live.pending.get(rid) || []), ...sevs]);
    }
    $("#c-found").textContent = String(live.found);
  }

  function resetLive() {
    clearTimeout(live.timer);
    Object.assign(live, { stage: 1, queue: [], rows: new Map(), pending: new Map(), found: 0, timer: null, total: 0 });
    $("#feed").innerHTML = "";
    $("#c-reqs").textContent = "0";
    $("#c-found").textContent = "0";
  }

  async function drained() {
    while (live.queue.length || live.timer) await sleep(60);
  }

  function beginProgress(name) {
    $("#p-file").textContent = name;
    notice($("#progress-error"), "");
    $("#p-back").hidden = true;
    resetLive();
    $("#p-fill").style.transition = "none";
    setProgress(1, 0);
    void $("#p-fill").offsetWidth;
    $("#p-fill").style.transition = "";
    show("s-progress");

    source?.close();
    source = new EventSource(`/api/jobs/${state.job}/events`);
    source.onmessage = async (e) => {
      const ev = JSON.parse(e.data);
      if (ev.type === "stage") {
        live.stage = ev.stage;
        setProgress(ev.stage, 0.1);
      } else if (ev.type === "batch") {
        setProgress(live.stage, 0.1 + 0.9 * (ev.done / ev.total));
      } else if (ev.type === "requirements") {
        live.total = ev.items.length;
        live.queue.push(...ev.items);
        pumpFeed();
      } else if (ev.type === "found") {
        onFound(ev.by_req || {});
      } else if (ev.type === "error") {
        source.close();
        notice($("#progress-error"), ev.message);
        $("#p-back").hidden = false;
      } else if (ev.type === "done") {
        source.close();
        await drained();
        setProgress(STAGES.length, 1);
        await sleep(450);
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
    const [docResp, fullResp, viewResp] = await Promise.all([
      fetch(`/api/jobs/${state.job}/document`),
      fetch(`/api/jobs/${state.job}/report?full=true`),
      fetch(`/api/jobs/${state.job}/view`),
    ]);
    state.doc = docResp.ok ? await docResp.json() : null;
    state.full = fullResp.ok ? await fullResp.json() : state.data;
    const v = viewResp.ok ? await viewResp.json() : {};
    state.viewAvailable = !!v.available;
    state.view = { hide_criteria: v.hide_criteria || [], min_severity: v.min_severity || "minor", dismissed: v.dismissed || [] };
    renderResult();
    show("s-result");
    requestAnimationFrame(() => { placeThumb(); if (state.tab === "doc") drawGutter(); });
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

  function renderResult(keepTab = false) {
    const d = state.data;
    const s = d.summary;
    const contra = s.by_criterion["противоречие"] || 0;
    const crit = s.by_severity.critical || 0;

    $("#v-dot").className = `dot dot-lg ${verdictTone(d.verdict.title)}`;
    $("#v-title").textContent = d.verdict.title;
    const pct = s.requirements ? Math.round((100 * s.with_critical) / s.requirements) : 0;
    const parts = [s.with_critical
      ? `Критичные дефекты у ${s.with_critical} из ${s.requirements} ${plural(s.requirements, "требования", "требований", "требований")} (${pct}%)`
      : "Критичных дефектов нет"];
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
    if (!keepTab) {
      state.filter = "all";
      state.query = "";
      state.section = null;
      $("#q").value = "";
    }
    renderApplied();
    renderChips();
    renderList();
    renderSet();
    renderAspects();
    renderMap();
    renderMeta();
    const hasDoc = !!state.doc;
    $("[data-tab='doc']").hidden = !hasDoc;
    if (hasDoc) renderDoc();
    if (!keepTab || (state.tab === "doc" && !hasDoc)) selectTab(hasDoc ? "doc" : "reqs", false);
    else selectTab(state.tab, false);
  }

  // ---- требования

  function renderChips() {
    const counts = { all: state.views.length, critical: 0, major: 0, minor: 0, ok: 0 };
    for (const v of state.views) counts[v.top] += 1;
    const chips = [["all", "Все"], ["critical", "Критично"], ["major", "Существенно"], ["minor", "Незначительно"], ["ok", "Без замечаний"]]
      .filter(([k]) => k === "all" || counts[k]);
    $("#chips").innerHTML = chips
      .map(([k, label]) => `<button type="button" class="chip" data-filter="${k}" aria-pressed="${state.filter === k}">${k !== "all" ? `<span class="dot ${k}"></span>` : ""}${label}<span class="count">${counts[k]}</span></button>`)
      .join("");
  }

  function renderList() {
    const q = norm(state.query);
    const rows = state.views.filter((v) => {
      if (state.filter !== "all" && v.top !== state.filter) return false;
      if (state.section && !state.section.ids.has(v.req.report_id)) return false;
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
    $("#sec-filter").hidden = !state.section;
    if (state.section) $("#sec-filter-name").textContent = state.section.name;
  }

  $("#chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    state.filter = chip.dataset.filter;
    for (const c of $$(".chip")) c.setAttribute("aria-pressed", String(c === chip));
    renderList();
  });
  $("#q").addEventListener("input", (e) => { state.query = e.target.value; renderList(); });
  $("#sec-filter-x").addEventListener("click", () => { state.section = null; renderList(); });
  for (const id of ["#req-list", "#tab-set"]) {
    $(id).addEventListener("click", (e) => {
      const ref = e.target.closest("[data-req]");
      if (ref) openSheet(ref.dataset.req, ref);
    });
  }

  // ---- набор

  function quoteBlock(o) {
    return `<div class="quote"><button type="button" class="quote-ref" data-req="${esc(o.requirement_id)}">${esc(o.requirement_id)}</button><span class="quote-text">«${esc(plain(o.quote))}»</span></div>`;
  }

  function fixBlock(text) {
    return text ? `<div class="fix"><span class="fix-label">Как исправить</span>${esc(text)}</div>` : "";
  }

  function renderSet() {
    const setVs = state.data.set_violations.filter((v) => !v.aspect && !v.see_also);
    const contra = setVs.filter((v) => v.criterion === "противоречие");
    const others = setVs.filter((v) => v.criterion !== "противоречие");
    let html = "";
    if (contra.length) {
      html += `<h2 class="group-title">Противоречия <span class="count">${contra.length}</span></h2>`;
      html += contra.map((v) => {
        const occ = v.occurrences?.length ? v.occurrences : [{ requirement_id: v.requirement_id || "", quote: v.quote }];
        const quotes = occ.map(quoteBlock).join(`<span class="pair-sep" aria-hidden="true">↔</span>`);
        const expl = v.explanation.replace(/^Противоречие между [^:]+:\s*/, "");
        return `<article class="card pair"><div class="pair-head"><span class="dot ${v.severity}"></span>${esc(v.id)}${dismissBtn(v)}</div><div class="pair-quotes${occ.length > 2 ? " is-many" : ""}">${quotes}</div><p class="pair-expl">${esc(expl)}</p>${fixBlock(v.fix_suggestion)}</article>`;
      }).join("");
    }
    const groups = new Map();
    for (const v of others) {
      if (!groups.has(v.criterion)) groups.set(v.criterion, []);
      groups.get(v.criterion).push(v);
    }
    for (const [crit, items] of groups) {
      html += `<h2 class="group-title">${esc(cap(crit))} <span class="count">${items.length}</span></h2><div class="card">`;
      html += items.map((v) => {
        const refs = (v.related_requirement_ids || []).map((r) => `<button type="button" class="quote-ref" data-req="${esc(r)}">${esc(r)}</button>`).join(" ");
        return `<div class="item"><div class="item-head"><span class="dot ${v.severity}"></span>${esc(v.id)}${refs ? `<span class="item-refs">&nbsp;${refs}</span>` : ""}${dismissBtn(v)}</div><p class="item-sub">${esc(v.explanation)}</p>${v.quote ? `<p class="item-quote">«${esc(plain(v.quote))}»</p>` : ""}</div>`;
      }).join("");
      html += `</div>`;
    }
    $("#tab-set").innerHTML = html || `<p class="empty muted">Нарушений уровня набора нет</p>`;
  }

  // ---- полнота

  function renderAspects() {
    const items = state.data.completeness || [];
    if (!items.length) {
      $("#tab-aspects").innerHTML = `<p class="empty muted">Проверка полноты не выполнялась</p>`;
      return;
    }
    const order = { missing: 0, partial: 1, covered: 2, not_applicable: 3 };
    const sorted = [...items].sort((a, b) => order[a.status] - order[b.status]);
    $("#tab-aspects").innerHTML = `<div class="card">${sorted.map((a) => {
      const note = a.status === "not_applicable" ? a.not_applicable_reason : a.status !== "covered" ? (a.missing_items || []).join("; ") : "";
      return `<div class="aspect${a.status === "not_applicable" ? " is-na" : ""}"><span class="aspect-name">${esc(a.name)}</span><span class="aspect-status"><span class="dot ${a.status}"></span>${ASPECT_RU[a.status] || a.status}</span>${note ? `<span class="aspect-note">${esc(cap(note))}</span>` : ""}</div>`;
    }).join("")}</div>`;
  }

  function renderMeta() {
    const p = state.data.passport;
    const actual = (p.models_seen && p.models_seen.length ? p.models_seen : p.llm?.cached_models) || [];
    const model = actual.length && actual.join(", ") !== p.requested_model ? `${p.requested_model} → ${actual.join(", ")}` : p.requested_model;
    const rows = [["Модель", model], ["Версия", p.agent_version], ["Время", `${String(p.duration_s).replace(".", ",")} с`]];
    $("#meta").innerHTML = rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("");
    for (const fmt of ["md", "html", "json", "csv"]) $(`#dl-${fmt}`).href = `/api/jobs/${state.job}/download/${fmt}`;
  }

  // ------------------------------------------------------------------ режим «Документ»

  const TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

  function renderDoc() {
    const D = state.doc;
    const text = D.text;
    const marks = D.marks;
    // у каждого символа — индекс самой серьёзной отметки
    const top = new Int32Array(text.length).fill(-1);
    const order = marks.map((m, i) => i).sort((a, b) => SEV[marks[a].severity] - SEV[marks[b].severity]);
    for (const i of order) for (let k = marks[i].start; k < marks[i].end && k < text.length; k++) top[k] = i;

    const headingAt = new Map(D.sections.map((s) => [s.start, s.level]));
    const minLevel = Math.min(9, ...D.sections.map((s) => s.level));

    function run(a, b, hidden) {
      let out = "", cur = -2, buf = "", runStart = a;
      const flush = (end) => {
        if (!buf) return;
        out += cur >= 0 ? `<mark class="${marks[cur].severity}" data-m="${cur}" data-a="${runStart}" data-b="${end}">${esc(buf)}</mark>` : esc(buf);
        buf = "";
      };
      for (let i = a; i < b; i++) {
        if (hidden && hidden.has(i)) continue;
        if (top[i] !== cur) { flush(i); cur = top[i]; runStart = i; }
        buf += text[i];
      }
      flush(b);
      return out;
    }

    function inlineHidden(a, b) {
      const h = new Set();
      const line = text.slice(a, b);
      for (const m of line.matchAll(/\*\*/g)) { h.add(a + m.index); h.add(a + m.index + 1); }
      for (const m of line.matchAll(/`/g)) h.add(a + m.index);
      return h;
    }

    const lines = [];
    let pos = 0;
    for (const ln of text.split("\n")) { lines.push([pos, pos + ln.length]); pos += ln.length + 1; }

    let html = "", table = null, fence = false;
    const closeTable = () => { if (table) { html += `<div class="doc-table-wrap"><table>${table}</table></div>`; table = null; } };

    for (const [a, b] of lines) {
      const raw = text.slice(a, b);
      const t = raw.trim();
      if (/^```/.test(t)) { closeTable(); fence = !fence; continue; }
      if (fence) { html += `<pre class="code" data-a="${a}" data-b="${b}">${run(a, b)}</pre>`; continue; }
      if (!t) { closeTable(); continue; }
      if (/^\|/.test(t) || (t.includes(" | ") && D.format !== "md")) {
        if (TABLE_SEP.test(t)) continue;
        const bars = [];
        for (let i = a; i < b; i++) if (text[i] === "|") bars.push(i);
        const edges = [a - 1, ...bars, b];
        let cells = "";
        for (let k = 0; k < edges.length - 1; k++) {
          let s = edges[k] + 1, e = edges[k + 1];
          while (s < e && /\s/.test(text[s])) s++;
          while (e > s && /\s/.test(text[e - 1])) e--;
          if ((k === 0 || k === edges.length - 2) && s === e) continue; // крайние «|»
          cells += `<td>${run(s, e, inlineHidden(s, e))}</td>`;
        }
        table = (table || "") + `<tr data-a="${a}" data-b="${b}">${cells}</tr>`;
        continue;
      }
      closeTable();
      if (/^-{3,}$/.test(t)) { html += `<div class="hr"></div>`; continue; }
      const hm = raw.match(/^(\s*)(#{1,6})\s+/);
      const lvl = hm ? hm[2].length : headingAt.has(a) ? headingAt.get(a) - minLevel + 1 : 0;
      if (lvl) {
        const skip = hm ? hm[0].length : 0;
        const tag = `h${Math.min(4, Math.max(1, lvl))}`;
        html += `<${tag} data-a="${a}" data-b="${b}">${run(a + skip, b, inlineHidden(a, b))}</${tag}>`;
        continue;
      }
      const bm = raw.match(/^(\s*)[*\-•]\s+/);
      if (bm) {
        html += `<p class="li" data-a="${a}" data-b="${b}">${run(a + bm[0].length, b, inlineHidden(a, b))}</p>`;
        continue;
      }
      html += `<p data-a="${a}" data-b="${b}">${run(a, b, inlineHidden(a, b))}</p>`;
    }
    closeTable();
    $("#doc").innerHTML = html;
  }

  // поля: скобки противоречий между двумя местами документа
  function blockAt(offset) {
    let best = null;
    for (const el of $$("#doc [data-a]:not(mark)")) {
      const a = Number(el.dataset.a), b = Number(el.dataset.b);
      if (offset >= a && offset <= b) return el;
      if (a <= offset) best = el;
    }
    return best;
  }

  function drawGutter() {
    const svg = $("#gutter");
    svg.innerHTML = "";
    if (!state.doc || state.tab !== "doc") return;
    const cardTop = $(".doc-card").getBoundingClientRect().top;
    const links = state.doc.contradictions.map((l) => {
      const ys = l.ends.map((e) => {
        const el = blockAt(e.start);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { y: r.top - cardTop + Math.min(r.height / 2, 13), el };
      }).filter(Boolean);
      ys.sort((p, q) => p.y - q.y);
      return { l, ys };
    }).filter((x) => x.ys.length >= 2 && x.ys[x.ys.length - 1].y - x.ys[0].y > 1);

    // дорожки: пересекающиеся скобки уходят правее
    links.sort((p, q) => (p.ys.at(-1).y - p.ys[0].y) - (q.ys.at(-1).y - q.ys[0].y));
    const lanes = [];
    for (const k of links) {
      const lo = k.ys[0].y, hi = k.ys.at(-1).y;
      let lane = 0;
      while ((lanes[lane] || []).some(([a, b]) => lo < b + 6 && hi > a - 6)) lane++;
      (lanes[lane] = lanes[lane] || []).push([lo, hi]);
      k.lane = lane;
    }
    const w = svg.getBoundingClientRect().width || 56;
    // засечки начинаются у правого края текста
    const textRight = $("#doc").getBoundingClientRect().right;
    const lead = Math.min(0, textRight - svg.getBoundingClientRect().left + 12);
    const step = Math.min(10, (w - 12) / Math.max(1, lanes.length));
    for (const k of links) {
      const x = 8 + k.lane * step;
      const g = document.createElementNS(SVG, "g");
      let d = "";
      for (const p of k.ys) d += `M${lead} ${p.y} H${x} `;
      d += `M${x} ${k.ys[0].y} V${k.ys.at(-1).y}`;
      for (const cls of ["link", "hit"]) {
        const path = document.createElementNS(SVG, "path");
        path.setAttribute("d", d);
        path.setAttribute("class", cls);
        g.append(path);
      }
      for (const p of k.ys) {
        const c = document.createElementNS(SVG, "circle");
        c.setAttribute("cx", String(lead));
        c.setAttribute("cy", String(p.y));
        c.setAttribute("r", "2.5");
        c.setAttribute("class", "knot");
        g.append(c);
      }
      g.addEventListener("mouseenter", (e) => {
        for (const p of k.ys) p.el.classList.add("is-linked");
        tipShow(e.currentTarget, `<div class="tip-row"><span class="dot critical"></span><b>${esc(k.l.id)}</b>&nbsp;противоречие</div><div class="tip-sub">${esc(k.l.ends.map((x) => x.req).join(" ↔ "))}</div>`);
      });
      g.addEventListener("mouseleave", () => { for (const p of k.ys) p.el.classList.remove("is-linked"); tipHide(); });
      g.addEventListener("click", () => openSheet(k.l.ends[0].req, null));
      svg.append(g);
    }
  }

  let gutterFrame = 0;
  new ResizeObserver(() => {
    cancelAnimationFrame(gutterFrame);
    gutterFrame = requestAnimationFrame(() => { if (state.tab === "doc") drawGutter(); });
  }).observe($("#doc"));

  // подсказка при наведении
  const tip = $("#tip");
  function tipShow(target, html) {
    tip.innerHTML = html;
    tip.hidden = false;
    const r = target.getBoundingClientRect();
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    const x = Math.min(Math.max(8, r.left + r.width / 2 - tw / 2), innerWidth - tw - 8);
    let y = r.top - th - 8;
    if (y < 60) y = r.bottom + 8;
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  }
  function tipHide() { tip.hidden = true; }

  $("#doc").addEventListener("mouseover", (e) => {
    const m = e.target.closest("mark");
    if (!m) return;
    const a = Number(m.dataset.a), b = Number(m.dataset.b);
    const seen = new Set();
    const rows = state.doc.marks
      .filter((x) => x.start < b && x.end > a)
      .sort((p, q) => SEV[q.severity] - SEV[p.severity])
      .filter((x) => { const k = x.criterion + x.severity; if (seen.has(k)) return false; seen.add(k); return true; })
      .map((x) => `<div class="tip-row"><span class="dot ${x.severity}"></span>${esc(cap(x.criterion))}${x.set ? ` · ${esc(x.set)}` : ""}</div>`)
      .join("");
    const req = state.doc.marks[Number(m.dataset.m)].req;
    tipShow(m, `${rows}<div class="tip-sub">${esc(req)}</div>`);
  });
  $("#doc").addEventListener("mouseout", (e) => { if (e.target.closest("mark")) tipHide(); });
  $("#doc").addEventListener("click", (e) => {
    const m = e.target.closest("mark");
    if (m) { tipHide(); openSheet(state.doc.marks[Number(m.dataset.m)].req, m); }
  });

  // ------------------------------------------------------------------ карта

  function renderMap() {
    const d = state.data;
    const sections = [...(d.sections || [])]
      .map((s) => ({ ...s, label: s.label || `${s.number || ""} ${s.title || s.heading || ""}`.trim() }))
      .sort((a, b) => a.start - b.start);
    const viewBy = new Map(state.views.map((v) => [v.req.report_id, v]));
    const starts = sections.map((s) => s.start);
    const sectionOf = (pos) => {
      let lo = 0, hi = starts.length - 1, ans = -1;
      while (lo <= hi) { const mid = (lo + hi) >> 1; if (starts[mid] <= pos) { ans = mid; lo = mid + 1; } else hi = mid - 1; }
      return ans;
    };
    // уровень «частей»: наименьший уровень, на котором больше одного раздела
    const levels = [...new Set(sections.map((s) => s.level))].sort((a, b) => a - b);
    const partLevel = levels.find((l) => sections.filter((s) => s.level === l).length > 1) ?? levels[0];

    const parts = new Map();
    for (const r of d.requirements) {
      const i = r.start == null ? -1 : sectionOf(r.start);
      const leaf = i >= 0 ? sections[i] : null;
      let part = null;
      for (let k = i; k >= 0; k--) if (sections[k].level === partLevel) { part = sections[k]; break; }
      if (leaf && leaf.level < partLevel) part = leaf;
      const pKey = part ? part.start : -1;
      if (!parts.has(pKey)) parts.set(pKey, { name: part ? part.label : "Документ", blocks: new Map() });
      const P = parts.get(pKey);
      const lKey = leaf ? leaf.start : -1;
      if (!P.blocks.has(lKey)) P.blocks.set(lKey, { name: leaf ? leaf.label : "Без раздела", ids: [] });
      P.blocks.get(lKey).ids.push(r.report_id);
    }

    let html = `<div class="map-scale">Доля требований с критичными дефектами<i></i></div>`;
    for (const P of parts.values()) {
      const all = [...P.blocks.values()].flatMap((b) => b.ids);
      const critAll = all.filter((id) => viewBy.get(id)?.top === "critical").length;
      html += `<section class="part"><div class="part-head"><h3 class="part-title">${esc(P.name)}</h3><span class="part-stat">${critAll} из ${all.length} с критичными</span></div><div class="blocks">`;
      for (const B of P.blocks.values()) {
        const crit = B.ids.filter((id) => viewBy.get(id)?.top === "critical").length;
        const viol = B.ids.reduce((n, id) => n + (viewBy.get(id)?.dots.length || 0), 0);
        const heat = Math.round(3 + 30 * (crit / B.ids.length));
        html += `<button type="button" class="block" style="--n:${B.ids.length};--heat:${heat}%" data-block="${esc(B.name)}" data-ids="${esc(B.ids.join(","))}"><span class="block-name">${esc(B.name)}</span><span class="block-meta"><span>${B.ids.length} треб.</span><span>${viol ? `${viol} ${plural(viol, "нарушение", "нарушения", "нарушений")}` : "без нарушений"}</span></span></button>`;
      }
      html += `</div></section>`;
    }
    $("#map").innerHTML = html;
    renderArcs(parts);
  }

  $("#map").addEventListener("click", (e) => {
    const b = e.target.closest("[data-ids]");
    if (!b) return;
    state.section = { name: b.dataset.block, ids: new Set(b.dataset.ids.split(",")) };
    state.filter = "all";
    renderChips();
    renderList();
    selectTab("reqs", false);
    $("#tabs").scrollIntoView({ behavior: reduceMotion.matches ? "auto" : "smooth", block: "start" });
  });

  function renderArcs(parts) {
    const svg = $("#arcs");
    const reqs = state.data.requirements;
    const W = 1000, pad = 24, base = 220;
    const xs = new Map(reqs.map((r, i) => [r.report_id, pad + (i * (W - 2 * pad)) / Math.max(1, reqs.length - 1)]));
    const contra = state.data.set_violations.filter((v) => v.criterion === "противоречие" && !v.see_also);
    const viewBy = new Map(state.views.map((v) => [v.req.report_id, v]));
    let maxH = 40;
    const pairs = [];
    for (const v of contra) {
      const ids = (v.related_requirement_ids || []).filter((id) => xs.has(id));
      for (let k = 1; k < ids.length; k++) {
        const x1 = xs.get(ids[0]), x2 = xs.get(ids[k]);
        const h = Math.min(base - 16, 18 + Math.abs(x2 - x1) * 0.42);
        maxH = Math.max(maxH, h);
        pairs.push({ v, x1: Math.min(x1, x2), x2: Math.max(x1, x2), h, a: ids[0] });
      }
    }
    const top = base - maxH - 28;
    svg.setAttribute("viewBox", `0 ${top} ${W} ${base + 38 - top}`);
    const involved = new Set(contra.flatMap((v) => v.related_requirement_ids || []));
    let out = `<line class="base" x1="${pad}" y1="${base}" x2="${W - pad}" y2="${base}"/>`;
    [...parts.values()].forEach((P, i) => {
      const firstId = [...P.blocks.values()][0]?.ids[0];
      const x = xs.get(firstId);
      if (x == null) return;
      if (i > 0) out += `<line class="part-line" x1="${x - 6}" y1="${top + 4}" x2="${x - 6}" y2="${base + 6}"/>`;
      out += `<text class="part-lbl" x="${Math.max(pad, x - 2)}" y="${top + 14}">${esc(P.name.length > 28 ? P.name.slice(0, 27) + "…" : P.name)}</text>`;
    });
    for (const p of pairs) {
      const d = `M${p.x1} ${base} C${p.x1} ${base - p.h * 1.33}, ${p.x2} ${base - p.h * 1.33}, ${p.x2} ${base}`;
      out += `<g class="pair" data-req="${esc(p.a)}" data-v="${esc(p.v.id)}"><path class="arc" d="${d}"/><path class="hit" d="${d}"/></g>`;
    }
    const lastX = [-1e9, -1e9]; // подписи в два ряда, без наложений
    for (const r of reqs) {
      const x = xs.get(r.report_id);
      const t = viewBy.get(r.report_id)?.top || "ok";
      const on = involved.has(r.report_id);
      out += `<circle class="node ${t}" cx="${x}" cy="${base}" r="${on ? 5 : 3.5}"/>`;
      if (!on) continue;
      const row = x - lastX[0] >= 42 ? 0 : x - lastX[1] >= 42 ? 1 : -1;
      if (row < 0) continue;
      lastX[row] = x;
      out += `<text class="lbl" x="${x}" y="${base + 18 + row * 13}" text-anchor="middle">${esc(r.report_id)}</text>`;
    }
    svg.innerHTML = out;
  }

  $("#arcs").addEventListener("mouseover", (e) => {
    const g = e.target.closest("g.pair");
    if (!g) return;
    const v = state.data.set_violations.find((x) => x.id === g.dataset.v);
    if (!v) return;
    for (const el of $$(`#arcs g.pair[data-v="${g.dataset.v}"]`)) el.classList.add("is-hot");
    const expl = v.explanation.replace(/^Противоречие между [^:]+:\s*/, "");
    tipShow(g, `<div class="tip-row"><span class="dot critical"></span><b>${esc(v.id)}</b>&nbsp;${esc((v.related_requirement_ids || []).join(" ↔ "))}</div><div class="tip-sub">${esc(expl.length > 160 ? expl.slice(0, 159) + "…" : expl)}</div>`);
  });
  $("#arcs").addEventListener("mouseout", (e) => {
    if (!e.target.closest("g.pair")) return;
    for (const el of $$("#arcs g.is-hot")) el.classList.remove("is-hot");
    tipHide();
  });
  $("#arcs").addEventListener("click", (e) => {
    const g = e.target.closest("g.pair");
    if (g) { tipHide(); openSheet(g.dataset.req, null); }
  });

  // ------------------------------------------------------------------ переключатель разделов

  const tabs = $("#tabs");
  function placeThumb() {
    const b = $(`[data-tab="${state.tab}"]`, tabs);
    if (!b || !b.offsetWidth) return;
    const thumb = $(".segmented-thumb", tabs);
    thumb.style.width = `${b.offsetWidth}px`;
    thumb.style.transform = `translateX(${b.offsetLeft - 2}px)`;
  }
  function selectTab(name, focus = true) {
    state.tab = name;
    for (const b of $$("[data-tab]", tabs)) {
      const on = b.dataset.tab === name;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      if (on && focus) b.focus();
    }
    for (const p of $$(".panel")) p.classList.toggle("is-active", p.id === `tab-${name}`);
    tipHide();
    requestAnimationFrame(() => { placeThumb(); if (name === "doc") drawGutter(); });
  }
  tabs.addEventListener("click", (e) => {
    const b = e.target.closest("[data-tab]");
    if (b) selectTab(b.dataset.tab, false);
  });
  tabs.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const btns = $$("[data-tab]", tabs).filter((b) => !b.hidden);
    const i = btns.findIndex((b) => b.dataset.tab === state.tab);
    const next = btns[(i + (e.key === "ArrowRight" ? 1 : btns.length - 1)) % btns.length];
    selectTab(next.dataset.tab);
  });
  addEventListener("resize", placeThumb);

  // ------------------------------------------------------------------ боковая панель

  const sheet = $("#sheet");
  const scrim = $("#scrim");

  function highlight(text, quotes) {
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
    for (const [a, b] of merged) { out += esc(text.slice(pos, a)) + `<mark>${esc(text.slice(a, b))}</mark>`; pos = b; }
    return out + esc(text.slice(pos));
  }

  function violationBlock(v, rid) {
    const ownQuote = v.occurrences?.find((o) => o.requirement_id === rid)?.quote || v.quote;
    const title = v.requirement_id ? cap(v.criterion) : `${cap(v.criterion)} · ${v.id}`;
    const see = v.see_also ? `<p class="v-see">См. ${esc(v.see_also)}</p>` : "";
    return `<section class="v"><div class="v-head"><span class="dot ${v.severity}"></span>${esc(title)}<span class="sev">${SEV_RU[v.severity] || ""}</span>${dismissBtn(v)}</div><p class="v-ref">${esc(v.standard_ref)}</p>${ownQuote ? `<p class="v-quote">«${esc(plain(ownQuote))}»</p>` : ""}<p class="v-expl">${esc(v.explanation)}</p>${see}${fixBlock(v.fix_suggestion)}</section>`;
  }

  function openSheet(rid, trigger) {
    const view = state.views.find((v) => v.req.report_id === rid);
    if (!view) return;
    const r = view.req;
    state.openReq = rid;
    closeSettings(false);
    if (trigger !== undefined) state.lastFocus = trigger || document.activeElement;
    $("#sh-id").textContent = r.report_id;
    $("#sh-sec").textContent = [r.section, r.page ? `стр. ${r.page}` : "", r.doc_id && r.doc_id !== "—" && r.doc_id !== r.report_id ? `ID в документе ${r.doc_id}` : ""].filter(Boolean).join(" · ");
    const items = [...view.items].sort((a, b) => SEV[b.severity] - SEV[a.severity]);
    const sets = view.set.filter((v) => !v.aspect);
    const quotes = [...items.map((v) => v.quote), ...sets.map((v) => v.occurrences?.find((o) => o.requirement_id === rid)?.quote)];
    const attrs = Object.entries(r.attributes || {}).map(([k, v]) => `<span><b>${esc(k)}</b> ${esc(v)}</span>`).join("");
    let body = `<p class="req-text">${highlight(plain(r.text), quotes.map(plain))}</p>`;
    if (attrs) body += `<p class="attrs">${attrs}</p>`;
    if (!items.length && !sets.length) body += `<p class="ok-note"><span class="dot ok"></span>Замечаний нет</p>`;
    body += items.map((v) => violationBlock(v, rid)).join("") + sets.map((v) => violationBlock(v, rid)).join("");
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
    state.openReq = null;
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
  scrim.addEventListener("click", () => { closeSheet(); closeSettings(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeSheet(); closeSettings(); }
    const panel = !sheet.hidden ? sheet : !settings.hidden ? settings : null;
    if (e.key === "Tab" && panel) {
      const f = $$("button, [href], input", panel).filter((el) => !el.disabled && el.offsetParent);
      if (!f.length) return;
      const [first, last] = [f[0], f[f.length - 1]];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });

  // ------------------------------------------------------------------ настройки (шестерёнка)

  const settings = $("#settings");

  function dismissBtn(v) {
    return state.viewAvailable ? `<button type="button" class="not-defect" data-dismiss="${esc(vkey(v))}">Не дефект</button>` : "";
  }

  function updateGear() {
    const onResult = $("#s-result").classList.contains("is-active");
    const active = onResult ? !viewIsDefault() : state.skip.size > 0;
    $(".gear-dot").hidden = !active;
  }

  function renderApplied() {
    const hidden = (state.full?.requirement_violations || []).concat(state.full?.set_violations || [])
      .filter((v) => !v.see_also).length - (state.data.summary.unique_violations ?? 0);
    const on = !viewIsDefault();
    $("#applied").hidden = !on;
    if (on) {
      const n = Math.max(0, hidden);
      $("#applied-text").textContent = n
        ? `Скрыто по настройкам: ${n} ${plural(n, "нарушение", "нарушения", "нарушений")}`
        : "Применены настройки отчёта";
    }
    updateGear();
  }

  function criteriaCounts() {
    const counts = new Map();
    for (const v of (state.full?.requirement_violations || []).concat(state.full?.set_violations || [])) {
      if (v.see_also) continue;
      counts.set(v.criterion, (counts.get(v.criterion) || 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1]);
  }

  function switchRow(name, label, checked, extra = "") {
    return `<label class="switch-row"><span>${esc(label)}${extra}</span><span class="switch"><input type="checkbox" name="${esc(name)}" ${checked ? "checked" : ""}><span></span></span></label>`;
  }

  function renderSettings() {
    const onResult = $("#s-result").classList.contains("is-active");
    let html = "";
    if (!onResult) {
      $("#st-title").textContent = "Настройки проверки";
      html += `<div class="st-group"><p class="st-title">Проверка набора требований</p><div class="st-list" data-group="skip">`;
      html += SET_CHECKS.map(([k, label]) => switchRow(k, label, !state.skip.has(k))).join("");
      html += `</div><p class="st-note">Каждое требование проверяется всегда. Отключённые проверки указываются в отчёте.</p></div>`;
    } else {
      $("#st-title").textContent = "Настройки отчёта";
      if (!state.viewAvailable) {
        html += `<p class="st-note">Настройки отчёта доступны после проверки документа.</p>`;
      } else {
        html += `<div class="st-group"><p class="st-title">Показывать</p><div class="seg-small" data-group="min">`;
        html += MIN_SEV.map(([k, label]) => `<button type="button" data-min="${k}" aria-pressed="${state.view.min_severity === k}">${label}</button>`).join("");
        html += `</div></div>`;
        html += `<div class="st-group"><p class="st-title">Критерии</p><div class="st-list" data-group="criteria">`;
        html += criteriaCounts().map(([c, n]) => switchRow(c, cap(c), !state.view.hide_criteria.includes(c), `<span class="count">${n}</span>`)).join("");
        html += `</div></div>`;
        if (state.view.dismissed.length) {
          const all = (state.full?.requirement_violations || []).concat(state.full?.set_violations || []);
          html += `<div class="st-group"><p class="st-title">Отмечено «не дефект»</p><div class="st-list">`;
          html += state.view.dismissed.map((key) => {
            const v = all.find((x) => vkey(x) === key);
            const name = v ? (v.requirement_id ? `${v.requirement_id} · ${v.criterion}` : `${v.id} · ${v.criterion}`) : key;
            return `<div class="dismissed-row"><span><b>${esc(name)}</b></span><button type="button" class="text-link inline" data-restore="${esc(key)}">Вернуть</button></div>`;
          }).join("");
          html += `</div></div>`;
        }
        if (!viewIsDefault()) html += `<button type="button" class="secondary st-reset" data-reset>Показать всё</button>`;
        html += `<p class="st-note">Скрытое не удаляется: сводка, вердикт и скачанные файлы пересчитываются, а в паспорте отчёта перечислено, что скрыто.</p>`;
      }
    }
    $("#st-body").innerHTML = html;
  }

  function openSettings() {
    closeSheet();
    renderSettings();
    state.lastFocus = $("#gear");
    settings.hidden = false;
    scrim.hidden = false;
    void settings.offsetWidth;
    settings.classList.add("is-open");
    scrim.classList.add("is-open");
    document.body.style.overflow = "hidden";
    $("#st-close").focus({ preventScroll: true });
  }

  function closeSettings(restoreFocus = true) {
    if (settings.hidden) return;
    settings.classList.remove("is-open");
    if (sheet.hidden) scrim.classList.remove("is-open");
    document.body.style.overflow = "";
    const done = () => { settings.hidden = true; if (sheet.hidden) scrim.hidden = true; };
    if (reduceMotion.matches) done();
    else setTimeout(done, 300);
    if (restoreFocus) $("#gear").focus({ preventScroll: true });
  }

  $("#gear").addEventListener("click", () => (settings.hidden ? openSettings() : closeSettings()));
  $("#st-close").addEventListener("click", () => closeSettings());

  let pending = null;
  async function applyView(next) {
    state.view = next;
    updateGear();
    if (!settings.hidden) renderSettings();
    clearTimeout(pending);
    pending = setTimeout(async () => {
      const box = $(".result");
      box.classList.add("updating");
      try {
        const resp = await fetch(`/api/jobs/${state.job}/view`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(state.view),
        });
        if (!resp.ok) throw new Error();
        const [rep, doc] = await Promise.all([fetch(`/api/jobs/${state.job}/report`), fetch(`/api/jobs/${state.job}/document`)]);
        state.data = await rep.json();
        state.doc = doc.ok ? await doc.json() : state.doc;
        const y = scrollY;
        renderResult(true);
        scrollTo({ top: y });
        if (state.openReq) openSheet(state.openReq);
      } catch {
        notice($("#upload-error"), "");
      } finally {
        box.classList.remove("updating");
      }
    }, 180);
  }

  $("#st-body").addEventListener("change", (e) => {
    const inp = e.target.closest("input[type=checkbox]");
    if (!inp) return;
    const group = inp.closest("[data-group]")?.dataset.group;
    if (group === "skip") {
      if (inp.checked) state.skip.delete(inp.name); else state.skip.add(inp.name);
      updateGear();
    } else if (group === "criteria") {
      const hide = new Set(state.view.hide_criteria);
      if (inp.checked) hide.delete(inp.name); else hide.add(inp.name);
      applyView({ ...state.view, hide_criteria: [...hide] });
    }
  });
  $("#st-body").addEventListener("click", (e) => {
    const min = e.target.closest("[data-min]");
    if (min) applyView({ ...state.view, min_severity: min.dataset.min });
    const restore = e.target.closest("[data-restore]");
    if (restore) applyView({ ...state.view, dismissed: state.view.dismissed.filter((k) => k !== restore.dataset.restore) });
    if (e.target.closest("[data-reset]")) applyView({ hide_criteria: [], min_severity: "minor", dismissed: [] });
  });
  $("#applied-reset").addEventListener("click", () => applyView({ hide_criteria: [], min_severity: "minor", dismissed: [] }));
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-dismiss]");
    if (!btn) return;
    e.stopPropagation();
    const key = btn.dataset.dismiss;
    if (!state.view.dismissed.includes(key)) applyView({ ...state.view, dismissed: [...state.view.dismissed, key] });
  }, true);

  // ------------------------------------------------------------------ новая проверка

  for (const el of $$("[data-action='home']")) {
    el.addEventListener("click", (e) => {
      e.preventDefault();
      source?.close();
      resetLive();
      closeSheet();
      closeSettings(false);
      input.value = "";
      setFile(null);
      state.data = null;
      show("s-upload");
    });
  }

  // ?job=<id> — открыть готовый результат (скриншоты, отладка)
  const params = new URLSearchParams(location.search);
  if (params.get("job")) {
    state.job = params.get("job");
    loadReport().catch(() => {});
  }
})();
