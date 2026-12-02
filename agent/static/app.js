// Incident Copilot console (Step 9). Plain JavaScript, no framework: it polls the APIs every few
// seconds and redraws only the parts whose data changed (so open sections stay open).

const CHAOS = "http://127.0.0.1:8090";          // chaos_server.py on your laptop (demo mode)
const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const state = { selected: null, userPicked: false, knownIds: new Set(), openSteps: new Set(), chaos: null, lastHtml: {} };

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  const body = res.headers.get("content-type")?.includes("json") ? await res.json() : await res.text();
  if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status, body });
  return body;
}

// Replace an element's HTML only when it changed (keeps scroll position and open <details>).
function draw(el, html) {
  if (!el || state.lastHtml[el.id] === html) return;
  state.lastHtml[el.id] = html;
  el.innerHTML = html;
}

const fmtTime = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour12: false }) : "-");
const ago = (iso) => {
  const s = Math.max(0, Math.round((Date.now() - new Date(iso)) / 1000));
  return s < 90 ? `${s}s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
};

// ------------------------------------------------------------------ shop health
async function refreshHealth() {
  try {
    const h = await api("/api/health");
    const pill = $("#health-pill");
    pill.className = "pill " + (h.healthy ? "pill-ok" : "pill-bad");
    pill.textContent = h.healthy ? "Shop healthy" : "Shop degraded";
    let html = `<span class="head">service</span><span class="head num">req/s</span><span class="head num">5xx</span><span class="head num">p95</span>`;
    for (const s of h.services) {
      html += `<span><span class="dot ${s.up ? "dot-ok" : "dot-bad"}"></span>${s.name}${s.up ? "" : ' <span class="red">down</span>'}</span>
        <span class="num">${s.rps.toFixed(1)}</span>
        <span class="num ${s.error_pct >= 5 ? "red" : ""}">${s.error_pct.toFixed(0)}%</span>
        <span class="num ${s.p95_s > 1 ? "red" : ""}">${s.p95_s == null ? "-" : s.p95_s.toFixed(2) + "s"}</span>`;
    }
    draw($("#health-table"), html);
    const free = h.db_pool_free, waiting = h.db_pool_waiting;
    draw($("#pool"), `orders DB pool: <b class="${free === 0 ? "red" : ""}">${free ?? "-"}/5 free</b>` +
      (waiting ? `, <span class="red">${waiting} waiting</span>` : ""));
  } catch {
    $("#health-pill").className = "pill pill-muted";
    $("#health-pill").textContent = "Prometheus unreachable";
  }
}

async function refreshHistory() {
  try {
    const { points } = await api("/api/health/history?minutes=15");
    if (!points.length) return;
    const W = 300, H = 60, n = points.length - 1 || 1;
    const maxRps = Math.max(1, ...points.map((p) => p.rps));
    const x = (i) => (i / n) * W;
    const errLine = points.map((p, i) => `${x(i).toFixed(1)},${(H - (p.error_pct / 100) * (H - 4)).toFixed(1)}`).join(" ");
    const rpsLine = points.map((p, i) => `${x(i).toFixed(1)},${(H - (p.rps / maxRps) * (H - 8)).toFixed(1)}`).join(" ");
    draw($("#spark"), `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Gateway errors and traffic, last 15 minutes">
        <polyline points="${rpsLine}" fill="none" stroke="var(--muted)" stroke-width="1" opacity=".6"/>
        <polygon points="0,${H} ${errLine} ${W},${H}" fill="var(--bad)" opacity=".18"/>
        <polyline points="${errLine}" fill="none" stroke="var(--bad)" stroke-width="1.6"/></svg>
      <p class="hint">Last 15 min: <span class="red">gateway errors %</span> · requests/s (grey)</p>`);
  } catch { /* chart is optional */ }
}

// ------------------------------------------------------------------ chaos lab (demo mode)
const FAULT_LABELS = {
  db_table_lock: "🔒 Database lock", postgres_down: "🛑 Postgres down", redis_down: "🛑 Redis down",
  redis_hang: "🧊 Redis frozen", payments_down: "🛑 Payments down", bad_config_deploy: "🚀 Bad deploy (orders)",
  gateway_timeout_misconfig: "⏱ Gateway timeout config", slow_bank_api: "🐢 Slow bank API",
};

async function refreshChaos() {
  const el = $("#chaos");
  try {
    const ctrl = new AbortController();
    setTimeout(() => ctrl.abort(), 1500);
    const c = await (await fetch(`${CHAOS}/status`, { signal: ctrl.signal })).json();
    state.chaos = c;
    const busy = !!c.running;
    let html = `<div class="row"><label class="hint" for="dur">Keep broken for</label>
      <select id="dur">${[120, 240, 360].map((d) => `<option value="${d}" ${d === (state.dur || 240) ? "selected" : ""}>${d / 60} min</option>`).join("")}</select></div>
      <div class="fault-grid">${c.faults.map((f) => `<button class="btn" data-fault="${f.name}" title="${esc(f.description)}" ${busy ? "disabled" : ""}>
        ${FAULT_LABELS[f.name] || f.name}</button>`).join("")}</div>`;
    if (busy) {
      const r = c.running, pct = 100 * (1 - r.seconds_left / r.duration);
      html += `<div class="running"><b>${FAULT_LABELS[r.fault] || r.fault}</b> · ${r.seconds_left}s left
        <div class="bar"><span style="width:${pct.toFixed(0)}%"></span></div>
        <div class="hint">${esc(r.log.at(-1) || "")}</div>
        <div class="row" style="margin-top:6px"><button class="btn" data-action="recover">Recover now</button></div></div>`;
    } else if (c.last) {
      html += c.last.error
        ? `<div class="callout callout-bad hint">Last run failed: ${esc(c.last.error)}</div>`
        : `<p class="hint">Last: ${FAULT_LABELS[c.last.fault] || c.last.fault} · answer key saved (${esc(c.last.record?.root_cause_service)} / ${esc(c.last.record?.root_cause_category)})</p>`;
    }
    html += `<p class="hint" style="margin-top:10px">Durability demo: crash the AI mid-investigation, then bring it back.</p>
      <div class="row"><button class="btn btn-bad" data-action="worker/kill">💥 Kill AI worker</button>
      <button class="btn" data-action="worker/start">▶ Start worker</button>
      ${busy ? "" : '<button class="btn" data-action="recover">Heal everything</button>'}</div>`;
    draw(el, html);
  } catch {
    state.chaos = null;
    draw(el, `<div class="offline">The chaos controller is not running, so the Break buttons are off.
      In a new terminal, from the project folder, run:<code>python chaos/chaos_server.py</code></div>`);
  }
}

$("#chaos").addEventListener("change", (e) => { if (e.target.id === "dur") state.dur = Number(e.target.value); });
$("#chaos").addEventListener("click", async (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  btn.disabled = true;
  try {
    if (btn.dataset.fault) {
      await api(`${CHAOS}/run/${btn.dataset.fault}?duration=${state.dur || 240}`, { method: "POST" });
      state.userPicked = false;  // follow the next incident automatically
    } else if (btn.dataset.action) {
      await api(`${CHAOS}/${btn.dataset.action}`, { method: "POST" });
    }
  } catch (err) {
    alert(err.body?.error || err.message);
  }
  refreshChaos();
});

// ------------------------------------------------------------------ incident list
function badge(inc) {
  if (inc.investigation_mode === "evaluation") return ["pill-muted", "Evaluation run"];
  if (inc.triage && inc.triage.investigated === false) return ["pill-muted", "Blip · skipped"];
  if (inc.remediation && !inc.remediation.decision) return ["pill-warn", "Needs approval"];
  if (inc.recovery?.recovered) return ["pill-ok", inc.postmortem ? "Resolved · report" : "Resolved"];
  if (inc.diagnosis) return ["pill-active", "Diagnosed"];
  if (inc.status === "open") return ["pill-active", "Investigating"];
  return ["pill-muted", inc.status.replaceAll("_", " ")];
}

async function refreshIncidents() {
  try {
    const list = (await api("/incidents")).sort((a, b) => b.opened_at.localeCompare(a.opened_at));
    const fresh = list.find((i) => !state.knownIds.has(i.id));
    if (fresh && state.knownIds.size && !state.userPicked) state.selected = fresh.id;  // a new incident: follow it
    list.forEach((i) => state.knownIds.add(i.id));
    if (!state.selected && list.length) state.selected = list[0].id;
    draw($("#incident-list"), list.slice(0, 40).map((inc) => {
      const [cls, label] = badge(inc);
      const what = inc.diagnosis ? `${inc.diagnosis.root_cause_service} / ${inc.diagnosis.root_cause_category}`
        : [...new Set(Object.values(inc.alerts).map((a) => a.name))].join(", ");
      return `<li data-id="${inc.id}" class="${inc.id === state.selected ? "selected" : ""}">
        <div class="meta"><div class="title">${esc(what)}</div><div class="sub">${fmtTime(inc.opened_at)} · ${inc.id}</div></div>
        <span class="pill ${cls}">${label}</span></li>`;
    }).join("") || '<li class="sub">No incidents yet.</li>');
  } catch { /* receiver restarting */ }
}

$("#incident-list").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-id]");
  if (!li) return;
  state.selected = li.dataset.id;
  state.userPicked = true;
  state.lastHtml = {};
  if ($("#inc-pm")) $("#inc-pm").innerHTML = "";
  showTab("incident");
  refreshIncidents();
  refreshIncident();
});

// ------------------------------------------------------------------ incident detail
const STAGES = [["alert", "Alert"], ["triage", "Triage"], ["investigate", "AI investigates"],
  ["approve", "Human approval"], ["recover", "Recovery"], ["report", "Postmortem"]];
const STAGE_LABEL = {
  waiting_for_related_alerts: "Collecting related alerts", triage: "Triage: is it still broken?",
  investigating: "AI is investigating", waiting_for_approval: "Waiting for your approval",
  remediating: "Applying the approved fix", monitoring_recovery: "Watching for recovery",
  writing_postmortem: "Writing the postmortem", done: "Done", skipped_transient: "Skipped: short blip",
};
const TOOL = {
  search_knowledge: ["📚", "Searched runbooks & past incidents"], service_overview: ["📊", "Service overview"],
  search_logs: ["📜", "Searched logs"], query_metrics: ["📈", "Queried metrics"], get_traces: ["🧵", "Looked at traces"],
  check_dependency: ["🩺", "Live dependency check"], submit_diagnosis: ["✅", "Submitted diagnosis"],
};

function stepperState(d) {
  const r = d.result || {}, stage = d.stage;
  const skipped = r.triage?.investigated === false || stage === "skipped_transient";
  const order = { waiting_for_related_alerts: 1, triage: 1, investigating: 2, waiting_for_approval: 3, remediating: 3,
    monitoring_recovery: 4, writing_postmortem: 5, done: 6, skipped_transient: 6 };
  const pos = order[stage] ?? (r.postmortem ? 6 : r.recovery ? 5 : r.investigation ? 3 : 1);
  return STAGES.map(([key, label], i) => {
    let cls = i < pos ? "done" : i === pos ? "current" : "";
    if (skipped && i >= 2) cls = "skipped";
    if (key === "approve" && pos > 3 && !r.remediation) cls = "skipped";  // no safe automated fix for this one
    return `<div class="st ${cls}">${label}</div>`;
  }).join("");
}

function answerKey(inc) {
  // Demo helper: compare with the fault injected from the Chaos lab (the answer key), when the times match.
  const c = state.chaos, run = c?.running || c?.last;
  if (!run || (!run.record && !c.running)) return "";
  const opened = new Date(inc.opened_at).getTime() / 1000;
  if (opened < run.started - 60 || opened > run.started + run.duration + 300) return "";
  const f = c.faults.find((x) => x.name === run.fault);
  if (!f) return "";
  const diag = inc.diagnosis;
  const match = diag && diag.root_cause_service === f.service && diag.root_cause_category === f.category;
  return `<div class="callout ${!diag ? "callout-info" : match ? "callout-ok" : "callout-bad"}">
    <b>Answer key</b> (fault injected from the Chaos lab): ${FAULT_LABELS[f.name] || f.name} → expected
    <b>${f.service} / ${f.category}</b>. ${!diag ? "Waiting for the AI's answer." : match ? "✅ The AI got it right." : "❌ The AI's answer differs."}</div>`;
}

async function refreshIncident() {
  const panel = $("#tab-incident");
  if (!state.selected) return;
  let d;
  try { d = await api(`/api/incidents/${state.selected}`); } catch { return; }
  const inc = d.incident, r = d.result || {}, inv = r.investigation || {}, diag = inv.diagnosis;
  if (!panel.querySelector("#inc-head")) {
    panel.innerHTML = `<section class="card" id="inc-head"></section><div id="inc-answer"></div>
      <section class="card"><h2>Agent investigation</h2><ol class="steps" id="inc-steps"></ol></section>
      <div class="two-col"><section class="card" id="inc-diag"></section><section class="card" id="inc-fix"></section></div>
      <section class="card"><h2>Postmortem</h2><div id="inc-pm-actions"></div><div id="inc-pm" class="md"></div></section>`;
  }
  inc.diagnosis = diag;
  const alerts = Object.values(inc.alerts).sort((a, b) => a.starts_at.localeCompare(b.starts_at));
  draw($("#inc-head"), `<div class="inc-head"><div><h3>${esc(inc.id)}</h3>
      <div class="sub">opened ${fmtTime(inc.opened_at)} (${ago(inc.opened_at)}) · ${alerts.length} alert${alerts.length === 1 ? "" : "s"}</div></div>
      <span class="pill ${d.stage === "done" ? "pill-ok" : d.stage === "waiting_for_approval" ? "pill-warn" : d.stage === "skipped_transient" ? "pill-muted" : "pill-active"}">
      ${esc(STAGE_LABEL[d.stage] || d.stage)}</span></div>
    <div class="stepper">${stepperState(d)}</div>
    <div class="chips">${alerts.map((a) => `<span class="chip ${a.severity === "critical" ? "critical" : ""}" title="${esc(a.first_description || a.description)}">
      <b>${esc(a.name)}</b>${esc(a.first_description || a.description)}</span>`).join("")}</div>`);
  draw($("#inc-answer"), answerKey(inc));

  // live agent steps
  let steps = d.steps.map((s, i) => {
    const [ico, name] = TOOL[s.tool] || ["🔧", s.tool];
    const key = `${inc.id}:${i}`;
    const args = s.tool === "submit_diagnosis" ? "" : esc(JSON.stringify(s.args)).slice(0, 160);
    return `<li><details data-key="${key}" ${state.openSteps.has(key) ? "open" : ""}><summary>
      <span class="ico">${ico}</span><span class="name">${s.step === 0 ? "Read runbooks & past incidents (automatic)" : name}</span>
      <span class="args">${args}</span><span class="prov">${s.step ? `step ${s.step} · ${esc(s.provider)}` : ""}</span></summary>
      <pre>${esc(s.result)}</pre></details></li>`;
  }).join("");
  if (r.triage?.investigated === false) {
    steps = `<li class="callout callout-info">⏭ Not investigated: ${esc(r.triage.reason)}.</li>`;
  } else if (d.stage === "investigating") {
    steps += `<li class="thinking">🤖 Thinking (LLM call #${d.llm_calls_started || 1})</li>`;
  } else if (!d.steps.length) {
    steps = `<li class="hint">${d.stage === "waiting_for_related_alerts" ? "Waiting 20 s for related alerts before starting" : "No investigation steps yet"}.</li>`;
  }
  draw($("#inc-steps"), steps);

  // diagnosis
  draw($("#inc-diag"), `<h2>Diagnosis</h2>` + (diag ? `<div class="diag-main">
      <div class="diag-cause">${esc(diag.root_cause_service)} <span>/</span> ${esc(diag.root_cause_category)}</div>
      <div class="conf"><div class="hint">confidence ${Math.round((diag.confidence || 0) * 100)}%</div>
      <div class="bar"><span style="width:${Math.round((diag.confidence || 0) * 100)}%"></span></div></div></div>
      <p>${esc(diag.summary)}</p>
      <b>Evidence</b><ul class="tight">${(diag.evidence || []).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>
      ${diag.ruled_out?.length ? `<b>Ruled out</b><ul class="tight">${diag.ruled_out.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
      ${diag.references?.length ? `<div class="chips">${diag.references.map((x) => `<span class="chip">📚 ${esc(x)}</span>`).join("")}</div>` : ""}
      <p class="hint">${inv.llm_calls ?? "-"} LLM calls · ${inv.tokens_total ?? "-"} tokens</p>`
    : inv.error ? `<div class="callout callout-bad">The AI could not finish: ${esc(inv.error)}</div>`
    : `<p class="hint">${r.triage?.investigated === false ? "Not investigated (short blip)." : "Waiting for the AI's diagnosis."}</p>`));

  // fix + recovery
  const rem = r.remediation, rec = r.recovery;
  let fix = `<h2>Fix & recovery</h2>`;
  if (rem && !rem.decision) {
    fix += `<div class="callout callout-warn"><b>The AI proposes:</b> ${esc(rem.proposed)}
      <div class="row" style="margin-top:8px"><button class="btn btn-ok" data-decide="approve">✅ Approve</button>
      <button class="btn btn-bad" data-decide="reject">Reject</button></div></div>`;
  } else if (rem) {
    fix += `<p><b>Proposed:</b> ${esc(rem.proposed)}<br><b>Decision:</b> ${esc(rem.decision)} by ${esc(rem.decided_by)}<br>
      <b>Outcome:</b> ${esc(rem.outcome || "not executed")}</p>`;
  } else if (diag) {
    fix += `<p class="hint">No safe automated fix for this category. Suggested next step: ${esc(diag.suggested_fix)}</p>`;
  }
  fix += rec ? `<div class="callout ${rec.recovered ? "callout-ok" : "callout-bad"}">${rec.recovered
      ? `🟢 Recovered, ${rec.minutes_from_alert_to_recovered} min after the incident opened.` : "Not recovered in the watch window."}</div>`
    : d.stage === "monitoring_recovery" ? `<p class="thinking">Watching for recovery</p>` : "";
  draw($("#inc-fix"), fix);

  draw($("#inc-pm-actions"), d.postmortem_draft
    ? `<div class="row"><button class="btn" data-pm="view">📄 Show postmortem draft</button>
       <button class="btn btn-primary" data-pm="publish">Publish to knowledge base</button></div>`
    : `<p class="hint">The draft is written after the incident recovers.</p>`);
}

$("#tab-incident").addEventListener("toggle", (e) => {
  const key = e.target.dataset?.key;
  if (key) e.target.open ? state.openSteps.add(key) : state.openSteps.delete(key);
}, true);

$("#tab-incident").addEventListener("click", async (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  const id = state.selected;
  try {
    if (btn.dataset.decide) {
      btn.disabled = true;
      await api(`/incidents/${id}/${btn.dataset.decide}?by=console`, { method: "POST" });
    } else if (btn.dataset.pm === "view") {
      $("#inc-pm").innerHTML = markdown(await api(`/incidents/${id}/postmortem`));
    } else if (btn.dataset.pm === "publish") {
      const res = await api(`/incidents/${id}/postmortem/publish?by=console`, { method: "POST" });
      $("#inc-pm").insertAdjacentHTML("afterbegin", `<div class="callout callout-ok">Published: ${esc(res.published)}. The agent will find it next time.</div>`);
    }
  } catch (err) {
    const detail = err.body?.detail;
    if (err.status === 409 && detail?.flagged_lines) {
      $("#inc-pm").insertAdjacentHTML("afterbegin", `<div class="callout callout-warn"><b>Not published: the fact-check flagged claims that contradict our records.</b>
        Edit <code>${esc(detail.file)}</code>, fix or delete these lines, then publish again:<ul class="tight">
        ${detail.flagged_lines.map((l) => `<li>${esc(l)}</li>`).join("")}</ul></div>`);
    } else {
      alert(typeof detail === "string" ? detail : err.message);
    }
  }
  refreshIncident();
});

// Tiny Markdown renderer for our postmortems (headings, quotes, lists, tables, **bold**, `code`).
function markdown(src) {
  const inline = (s) => esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>");
  let html = "", list = false, table = false;
  const close = () => { if (list) html += "</ul>"; if (table) html += "</table>"; list = table = false; };
  for (const line of src.split("\n")) {
    const flag = line.includes("⚠️ Review:") ? ' class="flagged"' : "";
    if (line.startsWith("|")) {
      if (/^\|[\s|:-]+\|$/.test(line)) continue;  // the |---|---| separator row
      if (!table) { close(); html += "<table>"; table = true; }
      html += `<tr${flag}>` + line.slice(1, -1).split("|").map((c) => `<td>${inline(c.trim())}</td>`).join("") + "</tr>";
    } else if (line.startsWith("- ")) {
      if (!list) { close(); html += "<ul>"; list = true; }
      html += `<li${flag}>${inline(line.slice(2))}</li>`;
    } else {
      close();
      if (line.startsWith("## ")) html += `<h2>${inline(line.slice(3))}</h2>`;
      else if (line.startsWith("# ")) html += `<h1>${inline(line.slice(2))}</h1>`;
      else if (line.startsWith("> ")) html += `<blockquote>${inline(line.slice(2))}</blockquote>`;
      else if (line.trim()) html += `<p>${inline(line)}</p>`;
    }
  }
  close();
  return html;
}

// ------------------------------------------------------------------ knowledge base tab
$("#kb-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("#kb-q").value.trim();
  if (!q) return;
  $("#kb-results").innerHTML = '<p class="hint">Searching…</p>';
  try {
    const res = await api(`/api/knowledge/search?q=${encodeURIComponent(q)}`);
    $("#kb-results").innerHTML = `<p class="hint">Vector search: ${res.vector_search ? "on" : "off (keywords only)"}</p>` +
      res.results.map((h, i) => `<div class="kb-hit"><b>[${i + 1}] ${esc(h.id)}</b> <span class="pill pill-muted">${esc(h.kind)}</span>
        <span class="hint">matched by ${Object.entries(h.ranks).map(([m, k]) => `${m} #${k}`).join(", ")}</span>
        <pre>${esc(h.text.slice(0, 700))}</pre></div>`).join("");
  } catch (err) {
    $("#kb-results").innerHTML = `<div class="callout callout-bad">${esc(err.body?.detail || err.message)}</div>`;
  }
});

// ------------------------------------------------------------------ evaluation tab (Step 10)
async function refreshEval() {
  const el = $("#eval");
  let s;
  try { s = await api("/api/eval/latest"); } catch {
    draw(el, `<div class="empty">No evaluation yet. With the stack running, from the project folder:
      <code>python eval/run_eval.py</code><br><span class="hint">It breaks each fault, lets the AI investigate it
      with and without the knowledge base, and scores the answers against the answer key.</span></div>`);
    return;
  }
  const c = s.conditions, kb = c.with_kb, no = c.without_kb;
  const stat = (v, l) => `<div class="stat"><div class="v">${v}</div><div class="l">${l}</div></div>`;
  const pct = (x) => (x ? `${x.accuracy_pct}% <small>(${x.correct}/${x.runs})</small>` : "-");
  const cell = (x) => {
    if (!x) return "-";
    const d = x.diagnosis;
    return d ? `${x.correct ? "✅" : "❌"} ${esc(d.root_cause_service)} / ${esc(d.root_cause_category)}
      <div class="hint">${x.llm_calls} calls · ${x.tokens} tokens · ${x.seconds} s</div>` : `❌ no answer<div class="hint">${esc(x.error)}</div>`;
  };
  draw(el, `<div class="stats">
      ${stat(pct(kb), "Correct root cause, <b>with</b> knowledge base")}
      ${stat(pct(no), "Correct root cause, <b>without</b> it (ablation)")}
      ${stat(`${s.detected}/${s.faults}`, `faults detected by alerts, avg ${s.avg_time_to_detect_s ?? "-"} s`)}
      ${stat(kb ? kb.avg_tokens : "-", `avg tokens per investigation (with KB)${no ? `; ${no.avg_tokens} without` : ""}`)}
    </div>
    <section class="card"><h2>Per fault · run ${esc(s.run_id)}</h2><div class="table-wrap"><table class="grid">
      <tr><th>Fault</th><th>Expected (answer key)</th><th>Detected</th><th>With knowledge base</th><th>Without</th></tr>
      ${s.rows.map((r) => `<tr><td>${FAULT_LABELS[r.fault] || r.fault}</td><td>${esc(r.expected_service)} / ${esc(r.expected_category)}</td>
        <td>${r.detected ? `${r.time_to_detect_s} s` : "missed"}</td><td>${cell(r.with_kb)}</td><td>${cell(r.without_kb)}</td></tr>`).join("")}
    </table></div><p class="hint">Generated ${fmtTime(s.generated_at)}. Report file: eval/results/${esc(s.run_id)}.md</p></section>`);
}

// ------------------------------------------------------------------ tabs + polling
function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("hidden", p.id !== `tab-${name}`));
}
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));

function every(ms, fn) { fn(); setInterval(fn, ms); }
every(3000, refreshHealth);
every(15000, refreshHistory);
every(2000, refreshChaos);
every(3000, refreshIncidents);
every(2000, refreshIncident);
every(15000, refreshEval);
