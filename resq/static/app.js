const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const api = async (path, opts={}) => {
  const r = await fetch(path, {headers:{"Content-Type":"application/json"}, ...opts});
  if (!r.ok) { let t = await r.text(); try { t = JSON.parse(t).detail || t } catch(e){}; throw new Error(t); }
  return r.json();
};
const pct = v => (v == null ? "–" : (100*v).toFixed(1) + "%");
const CLS = ["critical","high","medium","low"];
const COLOR = {critical:"#b91c1c", high:"#ea580c", medium:"#ca8a04", low:"#64748b"};
let RUN = null, EVENTS = [], HEALTH = null;

// ---------------- routing
function show(p){
  $$(".page").forEach(x => x.classList.toggle("on", x.id === "p-"+p));
  $$(".nav a").forEach(a => a.classList.toggle("on", a.dataset.p === p));
  if (p === "eval") loadEval();
  if (p === "runs") loadRuns();
}
window.addEventListener("hashchange", () => show((location.hash||"#overview").slice(1).split("/")[0]));

// ---------------- boot
async function boot(){
  HEALTH = await api("/api/health");
  $("#llmDot").className = "dot " + (HEALTH.llm.configured ? "ok" : "off");
  $("#llmTxt").textContent = HEALTH.llm.configured ? `LLM: ${HEALTH.llm.detail}` : "LLM: not configured (rule-based triage)";
  const order = ["validate_inputs","triage_llm","triage_rules","dedupe_and_geolocate","route_road_graph","route_euclid","allocate_milp","allocate_greedy","shortage_analysis","dispatch_orders","queue_notifications"];
  const byAgent = {};
  order.forEach(n => { const t = HEALTH.tools.find(x => x.name === n); if (t) (byAgent[t.agent] ??= []).push(t); });
  $("#ovFlow").innerHTML = Object.entries(byAgent).map(([a, ts]) =>
    `<div class="n ${ts.some(t=>t.consequential)?"h":""}"><b>${esc(a)}</b>${ts.map(t=>`<span class="mono">${esc(t.name)}</span>`).join("<br>")}</div>`
  ).join('<span class="arrow">→</span>');
  const pres = await api("/api/presets");
  $("#preset").innerHTML = pres.map(p => `<option value="${p.id}">${esc(p.label)}</option>`).join("");
  $("#preset").onchange = () => $("#customBox").style.display = $("#preset").value === "custom" ? "block" : "none";
  $("#ninc").oninput = e => $("#nv").textContent = e.target.value;
  $("#scar").oninput = e => $("#sv").textContent = e.target.value + "%";
  $("#runBtn").onclick = startRun;
  $$("#ctabs button").forEach(b => b.onclick = () => {
    $$("#ctabs button").forEach(x => x.classList.toggle("on", x === b));
    $$("#p-console .tabp").forEach(x => x.classList.toggle("on", x.id === "t-"+b.dataset.t));
  });
  $("#agentFilter").onchange = renderTimeline;
  $("#evalBtn").onclick = rerunEval;
  loadOverviewKpis();
  const h = (location.hash||"#overview").slice(1);
  if (h.startsWith("console/")) { show("console"); openRun(h.split("/")[1]); } else show(h || "overview");
}

async function loadOverviewKpis(){
  const e = await api("/api/eval");
  if (!e.available) { $("#ovKpis").innerHTML = `<div class="card kpi"><div class="l">Run <code>python -m eval.run_eval</code> to populate results.</div></div>`; return; }
  const P = e.allocation_summary.policies, t = e.allocation_summary.tests;
  const okFaults = e.faults.filter(f => f.status === "completed" && f.final_plan_violations === 0).length;
  $("#ovKpis").innerHTML = [
    [pct(P.milp.critical_coverage.mean), `Critical incidents served (MILP) vs ${pct(P.fcfs.critical_coverage.mean)} FCFS`],
    [`${t["milp_vs_fcfs:weighted_coverage"].wins}/${e.scenarios.length}`, `Scenarios where MILP beat FCFS (weighted coverage, p=${t["milp_vs_fcfs:weighted_coverage"].wilcoxon_p})`],
    [`${okFaults}/${e.faults.length}`, "Fault-injection runs recovered to a verified plan"],
    [e.triage.heldout_handwritten.needs_f1.toFixed(2), "Needs-extraction F1 on 30 hand-written held-out SMS"],
  ].map(([v,l]) => `<div class="card kpi"><div class="v">${v}</div><div class="l">${esc(l)}</div></div>`).join("");
}

// ---------------- console
async function startRun(){
  const btn = $("#runBtn"); btn.disabled = true; $("#runMsg").innerHTML = '<span class="spin"></span> Agents working…';
  const faults = [];
  if ($("#f_solver").checked) faults.push("solver_failure");
  if ($("#f_route").checked) faults.push("routing_down");
  if ($("#f_llm").checked) faults.push("llm_failure");
  const body = {preset: $("#preset").value, seed: +$("#seed").value, n_incidents: +$("#ninc").value,
    scarcity: +$("#scar").value/100, flood: $("#flood").value, policy: $("#policy").value, faults,
    corrupt_inventory: $("#f_inv").checked, use_llm: $("#useLlm").checked};
  try {
    const run = await api("/api/runs", {method:"POST", body: JSON.stringify(body)});
    location.hash = "console/" + run.id;
    await load(run);
    $("#runMsg").textContent = "";
  } catch(e) { $("#runMsg").innerHTML = `<span style="color:var(--bad)">${esc(e.message)}</span>`; }
  btn.disabled = false;
}
async function openRun(id){ try { await load(await api("/api/runs/"+id)); } catch(e){ $("#runMsg").textContent = e.message; } }
async function load(run){
  RUN = run; EVENTS = await api(`/api/runs/${run.id}/events`);
  render();
}

function statusPill(s){
  const m = {completed:"ok", awaiting_approval:"warn", failed:"bad", rejected:"bad", running:"info"};
  return `<span class="pill ${m[s]||"mute"}">${esc(s.replace("_"," "))}</span>`;
}

function render(){
  const r = RUN;
  $("#runBadge").innerHTML = `<span class="muted small mono">run ${r.id}</span> ${statusPill(r.status)}`;
  const A = r.allocation, inc = r.incidents || [];
  const crit = inc.filter(i => i.cls === "critical");
  const servedIds = new Set((A?.assignments||[]).map(o => o.incident));
  const totalMs = (r.steps||[]).reduce((s,x) => s + (x.ms||0), 0);
  $("#kpis").innerHTML = [
    [r.scenario.n_messages, "messages received"],
    [inc.length ? `${inc.length}` : "–", `incidents after de-duplication${r.review_queue ? ` · ${r.review_queue.length} to review` : ""}`],
    [A ? `${crit.filter(i=>servedIds.has(i.id)).length}/${crit.length}` : "–", "critical incidents covered"],
    [A ? `${A.assignments.reduce((s,o)=>s+o.people,0)}` : "–", `people covered · ${r.recoveries} recover${r.recoveries===1?"y":"ies"} · ${totalMs.toFixed(0)} ms`],
  ].map(([v,l]) => `<div class="card kpi"><div class="v">${v}</div><div class="l">${esc(l)}</div></div>`).join("");
  renderSteps(); renderApproval(); renderMap(); renderChecks(); renderIncidents(); renderShortage(); renderTimeline(); renderReview(); renderDispatch();
}

function renderSteps(){
  const r = RUN, plans = {};
  EVENTS.filter(e => ["plan","replan","resume"].includes(e.kind)).forEach(e => (e.data?.plan||[]).forEach(p => plans[p.tool] ??= p));
  let html = (r.steps||[]).map(s => {
    const p = plans[s.tool] || {};
    const alt = p.alternatives?.length ? `alt: ${p.alternatives.join(", ")}` : "";
    const lab = s.status === "ok" ? `${s.ms} ms` : s.status === "error" ? "failed → re-planned" : "rejected by verifier → re-planned";
    return `<div class="step ${s.status}" title="${esc(s.error||"")}"><div class="a">${esc(s.agent)}</div><div class="t">${esc(s.tool)}</div><div class="alt">${esc(lab)}${alt?"<br>"+esc(alt):""}</div></div>`;
  });
  if (r.status !== "completed") {
    const done = new Set((r.steps||[]).filter(s=>s.status==="ok").map(s=>s.tool));
    (r.plan||[]).filter(p => !done.has(p.tool)).forEach((p,i) => {
      const aw = i === 0 && r.status === "awaiting_approval";
      html.push(`<div class="step ${aw?"awaiting":"pending"}"><div class="a">${esc(p.agent)}${p.consequential?" · approval":""}</div><div class="t">${esc(p.tool)}</div><div class="alt">${aw?"waiting for human":"planned"}</div></div>`);
    });
  }
  $("#steps").innerHTML = html.join('<span class="arrow">→</span>');
  $("#planNote").textContent = r.banned?.length ? `banned this run: ${r.banned.join(", ")}` : "";
}

function renderApproval(){
  const r = RUN, box = $("#approvalBox");
  if (r.status === "awaiting_approval" && r.pending) {
    const s = r.pending.summary;
    const draw = Object.entries(s.stock_drawn||{}).map(([d,v]) => `<tr><td>${d}</td>${["water","food","med","shelter"].map(k=>`<td>${v[k]}</td>`).join("")}</tr>`).join("");
    box.innerHTML = `<div class="card approval"><div class="h"><h3>Human approval required · ${esc(r.pending.tool)}</h3><span class="pill warn">consequential action</span></div>
      <div class="b grid" style="grid-template-columns:1.2fr 1fr;gap:20px">
        <div><p style="margin-top:0">The <b>${esc(r.pending.agent)}</b> is ready to issue <b>${s.dispatches}</b> dispatch orders (policy <code>${esc(s.policy)}</code>, routing <code>${esc(s.routing)}</code>),
          covering <b>${s.people_covered}</b> people. Served by class: ${CLS.filter(c=>s.served_by_class[c]).map(c=>`<span class="pill ${c}">${c} ${s.served_by_class[c]}</span>`).join(" ")}.
          ${s.unserved_critical ? `<br><span style="color:var(--bad)"><b>${s.unserved_critical}</b> critical incident(s) remain unserved — see Shortages.</span>`:""}
          ${s.review_queue ? `<br><span class="muted">${s.review_queue} report(s) are in the review queue and not part of this plan.</span>`:""}</p>
          <table><tr><th>Depot</th><th>Water</th><th>Food</th><th>Med</th><th>Shelter</th></tr>${draw}</table></div>
        <div><label class="f">Approver</label><input id="apBy" value="duty officer">
          <label class="f">Note (optional)</label><textarea id="apNote" rows="2" placeholder="e.g. confirmed boat availability with D1"></textarea>
          <div style="display:flex;gap:8px;margin-top:10px"><button class="btn ok" id="apYes">Approve &amp; dispatch</button><button class="btn bad" id="apNo">Reject plan</button></div></div>
      </div></div>`;
    $("#apYes").onclick = () => decide(true); $("#apNo").onclick = () => decide(false);
  } else if (r.status === "rejected") {
    const a = r.approvals?.dispatch_orders || {};
    box.innerHTML = `<div class="note">Plan rejected by <b>${esc(a.by)}</b>${a.note?`: “${esc(a.note)}”`:""}. No orders were issued. Adjust the scenario or policy and run again.</div>`;
  } else if (r.status === "failed") {
    box.innerHTML = `<div class="note" style="border-color:var(--bad);background:var(--bad-soft)">Run failed: ${esc(r.error)}</div>`;
  } else box.innerHTML = "";
}

async function decide(approve){
  try { const run = await api(`/api/runs/${RUN.id}/decision`, {method:"POST", body: JSON.stringify({approve, by: $("#apBy").value || "operator", note: $("#apNote").value})});
    await load(run); } catch(e){ alert(e.message); }
}

function renderMap(){
  const m = RUN.scenario.map; if (!m) return;
  const X = x => 28 + x * 28.5, Y = y => 22 + y * 26.5;
  let s = "";
  let river = ""; for (let x = 0; x <= 26; x += 0.5) river += (x?"L":"M") + X(x) + " " + Y(10 + 3*Math.sin(x/4));
  s += `<path d="${river}" stroke="#bfdbfe" stroke-width="${m.flood==="high"?26:m.flood==="low"?14:4}" fill="none" stroke-linecap="round" opacity=".55"/>`;
  m.edges.forEach(e => { const a = m.nodes[e.a], b = m.nodes[e.b];
    s += `<line x1="${X(a.x)}" y1="${Y(a.y)}" x2="${X(b.x)}" y2="${Y(b.y)}" stroke="${e.flooded?"#60a5fa":"#cbd5e1"}" stroke-width="${e.flooded?1.6:2}" ${e.flooded?'stroke-dasharray="4 3"':""}/>`; });
  m.nodes.forEach(n => { s += `<circle cx="${X(n.x)}" cy="${Y(n.y)}" r="4" fill="${n.flooded?"#93c5fd":"#e2e8f0"}" stroke="#94a3b8" stroke-width=".6"><title>${esc(n.name)}${n.flooded?` — flooded ${n.flood_depth_m} m`:""}</title></circle>
      <text x="${X(n.x)+6}" y="${Y(n.y)-6}" font-size="9" fill="#94a3b8">${esc(n.name)}</text>`; });
  const deps = RUN.scenario.depots || [], dpos = {};
  deps.forEach(d => { const n = m.nodes[d.node]; dpos[d.id] = [X(n.x), Y(n.y)]; });
  const inc = RUN.incidents || [], A = RUN.allocation, pos = {}, cnt = {};
  inc.forEach(i => { const n = m.nodes[i.node]; const k = cnt[i.node] = (cnt[i.node]||0)+1;
    const ang = k * 2.1; pos[i.id] = [X(n.x) + (k>1?Math.cos(ang)*11:0), Y(n.y) + (k>1?Math.sin(ang)*11:0)]; });
  (A?.assignments||[]).forEach(o => { const [x1,y1] = dpos[o.depot], [x2,y2] = pos[o.incident];
    s += `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${o.vehicle==="boat"?"#7c3aed":"#0f172a"}" stroke-opacity=".7" stroke-width="2" ${o.vehicle==="boat"?'stroke-dasharray="5 3"':""}/>`; });
  const unserved = new Set((A?.unserved||[]).map(u => u.incident));
  inc.forEach(i => { const [x,y] = pos[i.id]; const r = 5 + Math.min(9, Math.sqrt(i.people)*1.6);
    s += `<circle cx="${x}" cy="${y}" r="${r}" fill="${COLOR[i.cls]}" fill-opacity=".85" stroke="${unserved.has(i.id)?"#111":"#fff"}" stroke-width="${unserved.has(i.id)?2:1.2}" ${unserved.has(i.id)?'stroke-dasharray="2 2"':""}><title>${esc(i.id)} ${i.cls} · ${i.people} people · ${i.needs.join(", ")}${unserved.has(i.id)?" · UNSERVED":""}\n${esc(i.text)}</title></circle>`; });
  deps.forEach(d => { const [x,y] = dpos[d.id];
    s += `<rect x="${x-8}" y="${y-8}" width="16" height="16" rx="3" fill="#0f172a"><title>${esc(d.name)}\nstock ${JSON.stringify(d.inventory)}\nfleet ${JSON.stringify(d.fleet)}</title></rect><text x="${x}" y="${y+4}" font-size="9" fill="#fff" text-anchor="middle" font-weight="700">${d.id}</text>`; });
  s += `<text x="10" y="592" font-size="10" fill="#94a3b8">Solid black: truck route · dashed purple: boat route · dashed ring: unserved · synthetic district, 24×20 km</text>`;
  $("#map").innerHTML = s;
}

function renderChecks(){
  const ev = EVENTS.filter(e => e.kind === "verify");
  if (!ev.length) { $("#checks").innerHTML = '<div class="muted">No checks yet.</div>'; return; }
  $("#checks").innerHTML = ev.map(e => {
    const tool = (e.message.match(/on (\w+):/)||[])[1];
    return `<div style="margin-bottom:10px"><div class="small muted mono">${esc(tool)}</div>` + e.data.results.map(c =>
      `<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 0;border-bottom:1px solid var(--line2)">
        <span class="mono" title="${esc(c.violations.join("\n"))}">${esc(c.check)}</span>
        ${c.passed ? '<span class="pill ok">pass</span>' : `<span class="pill ${c.severity==="error"?"bad":"warn"}">${c.severity==="error"?"fail":"warn"} · ${c.n}</span>`}</div>` +
      (!c.passed ? `<div class="small" style="color:${c.severity==="error"?"var(--bad)":"var(--warn)"};padding:2px 0 4px">${esc(c.violations.slice(0,3).join(" · "))}${c.n>3?" …":""}</div>` : "")
    ).join("") + "</div>"; }).join("");
}

function nodeName(id){ return RUN.scenario.map.nodes[id]?.name ?? "?"; }

function renderIncidents(){
  const inc = RUN.incidents; if (!inc) return;
  const A = RUN.allocation, asg = {}, uns = {};
  (A?.assignments||[]).forEach(o => asg[o.incident] = o); (A?.unserved||[]).forEach(u => uns[u.incident] = u);
  const rows = [...inc].sort((a,b) => CLS.indexOf(a.cls)-CLS.indexOf(b.cls) || b.score-a.score);
  $("#incTable").innerHTML = `<table><tr><th>Incident</th><th>Priority</th><th>People</th><th>Needs</th><th>Vulnerability / hazard</th><th>Location</th><th>Plan</th><th>Source</th></tr>` +
    rows.map(i => { const o = asg[i.id], u = uns[i.id];
      return `<tr><td class="mono">${i.id}${i.msgs.length>1?`<br><span class="muted">${i.msgs.length} msgs</span>`:""}</td>
      <td><span class="pill ${i.cls}">${i.cls}</span> <span class="muted small">${i.score}</span></td><td>${i.people}</td>
      <td>${i.needs.join(", ")}</td><td class="small">${[...i.vulns, ...i.hazards].join(", ")||"–"}</td>
      <td class="small">${esc(nodeName(i.node))}${i.flags.length?`<br><span class="muted">${esc(i.flags.join(", "))}</span>`:""}</td>
      <td class="small">${o ? `<span class="pill ok">${o.depot} · ${o.vehicle}${o.trips>1?` ×${o.trips}`:""}</span><br>ETA ${Math.round(o.eta_h*60)} min` : u ? `<span class="pill bad">unserved</span><br><span class="muted">${esc(u.reason)}</span>` : "–"}</td>
      <td class="small muted" style="min-width:260px;max-width:380px">${esc(i.text)}</td></tr>`; }).join("") + "</table>";
}

function renderShortage(){
  const s = RUN.shortage_report; if (!s) { $("#shortage").innerHTML = '<div class="empty">—</div>'; return; }
  const recs = s.recommendations.map(r => `<li><span class="pill ${r.type==="external_resupply"?"bad":r.type==="fleet_request"?"warn":"info"}">${r.type.replace("_"," ")}</span> <b>${r.qty} ${esc(r.resource)}</b> — ${esc(r.why)}</li>`).join("");
  const util = Object.entries(s.fleet_utilisation).map(([k,v]) => `<div class="row"><span class="mono">${k}</span><div class="track"><div class="fill" style="width:${Math.min(100,v*100)}%;background:${v>=.9?"var(--bad)":"var(--accent)"}"></div></div><span>${pct(v)}</span></div>`).join("");
  const resid = Object.entries(s.residual).map(([d,v]) => `<tr><td>${d}</td>${["water","food","med","shelter"].map(k=>`<td>${v[k]}</td>`).join("")}</tr>`).join("");
  $("#shortage").innerHTML = `<div class="grid g2"><div><h4 style="margin-bottom:8px">Supply-agent recommendations</h4><ul style="padding-left:18px;margin:0;line-height:2">${recs||"<li class='muted'>No shortages: all located incidents covered.</li>"}</ul>
    <h4 style="margin:16px 0 8px">Unmet demand (unserved incidents)</h4><table><tr><th>Water</th><th>Food</th><th>Med</th><th>Shelter</th><th>Evac seats</th></tr><tr>${["water","food","med","shelter"].map(k=>`<td>${s.unmet[k]}</td>`).join("")}<td>${s.unmet_seats}</td></tr></table>
    <p class="small muted">Unserved by class: ${Object.entries(s.unmet_by_class).map(([k,v])=>`${k} ${v}`).join(", ")||"none"} · unreachable: ${s.unreachable}</p></div>
    <div><h4 style="margin-bottom:8px">Fleet utilisation (vehicle-hours, 6 h horizon)</h4><div class="bars">${util}</div>
    <h4 style="margin:16px 0 8px">Residual stock after plan</h4><table><tr><th>Depot</th><th>Water</th><th>Food</th><th>Med</th><th>Shelter</th></tr>${resid}</table>
    ${RUN.data_fixes?.length?`<h4 style="margin:16px 0 8px">Data-steward fixes</h4><ul class="small">${RUN.data_fixes.map(f=>`<li>${esc(f)}</li>`).join("")}</ul>`:""}</div></div>`;
}

function renderTimeline(){
  const agents = [...new Set(EVENTS.map(e => e.agent))];
  const sel = $("#agentFilter"), cur = sel.value;
  sel.innerHTML = `<option value="">All agents (${EVENTS.length} events)</option>` + agents.map(a => `<option ${a===cur?"selected":""}>${esc(a)}</option>`).join("");
  const t0 = EVENTS[0]?.ts || 0;
  $("#timeline").innerHTML = EVENTS.filter(e => !sel.value || e.agent === sel.value).map(e =>
    `<li class="${e.kind}"><span class="ts">+${((e.ts-t0)*1000).toFixed(0)}ms</span><span class="ag">${esc(e.agent)}</span><span><span class="kind">${e.kind}</span>${esc(e.message)}</span></li>`).join("");
}

function renderReview(){
  const q = RUN.review_queue; if (!q) return;
  $("#review").innerHTML = q.length ? `<table><tr><th>Report</th><th>Why it needs a human</th><th>Message</th></tr>` + q.map(r =>
    `<tr><td class="mono">${r.id}</td><td class="small">${esc(r.flags.join(", "))}</td><td class="small">${esc(r.text)}</td></tr>`).join("") + "</table>"
    : '<div class="empty">No reports need manual review.</div>';
}

async function renderDispatch(){
  if (RUN.status !== "completed") { $("#dispatch").innerHTML = `<div class="empty">Dispatch orders appear after human approval.</div>`; return; }
  const [d, o] = await Promise.all([api(`/api/runs/${RUN.id}/records/dispatch`), api(`/api/runs/${RUN.id}/records/outbox`)]);
  const ap = RUN.approvals.dispatch_orders;
  $("#dispatch").innerHTML = `<p class="small muted" style="margin-top:0">Approved by <b>${esc(ap.by)}</b>${ap.note?` — “${esc(ap.note)}”`:""}. Orders persisted to SQLite.</p>
    <div class="grid g2"><div class="scroll"><table><tr><th>Order</th><th>Incident</th><th>From</th><th>ETA</th></tr>${d.map(x=>`<tr><td class="mono">${x.order_id}</td><td><span class="pill ${x.cls}">${x.incident}</span></td><td>${x.depot} · ${x.vehicle}${x.trips>1?` ×${x.trips}`:""}</td><td>${Math.round(x.eta_h*60)} min</td></tr>`).join("")}</table></div>
    <div class="scroll"><table><tr><th>To</th><th>Message</th><th>Status</th></tr>${o.map(x=>`<tr><td class="mono">${x.to_message}</td><td class="small">${esc(x.text)}</td><td><span class="pill mute">${esc(x.status)}</span></td></tr>`).join("")}</table></div></div>`;
}

// ---------------- eval
function barChart(items, max=1, fmt=pct){
  return `<div class="bars">${items.map(([l,v,c]) => `<div class="row"><span>${esc(l)}</span><div class="track"><div class="fill" style="width:${100*v/max}%;background:${c}"></div></div><span>${fmt(v)}</span></div>`).join("")}</div>`;
}
async function loadEval(){
  const e = await api("/api/eval");
  if (!e.available) { $("#evalBody").innerHTML = `<div class="empty">No results yet. Click “Re-run evaluation”.</div>`; return; }
  $("#evalAt").textContent = `generated ${e.generated_at} · ${e.runtime_s}s`;
  const P = e.allocation_summary.policies, T = e.allocation_summary.tests;
  const PC = {fcfs:"#94a3b8", greedy:"#f59e0b", milp:"var(--accent)", milp_gt_triage:"#334155"};
  const lab = {fcfs:"FCFS (baseline)", greedy:"Priority greedy", milp:"MILP (ResQ-AI)", milp_gt_triage:"MILP · perfect triage"};
  const pols = Object.keys(P);
  const tri = e.triage;
  $("#evalBody").innerHTML = `
  <div class="grid g3">
    <div class="card"><div class="h"><h3>Critical coverage</h3></div><div class="b">${barChart(pols.map(p=>[lab[p],P[p].critical_coverage.mean,PC[p]]))}<p class="small muted">Share of ground-truth critical incidents served. Mean of ${e.scenarios.length} scenarios.</p></div></div>
    <div class="card"><div class="h"><h3>Critical served ≤ 2 h</h3></div><div class="b">${barChart(pols.map(p=>[lab[p],P[p].critical_timely.mean,PC[p]]))}<p class="small muted">Served with first arrival within two hours.</p></div></div>
    <div class="card"><div class="h"><h3>Class-weighted coverage</h3></div><div class="b">${barChart(pols.map(p=>[lab[p],P[p].weighted_coverage.mean,PC[p]]))}<p class="small muted">Note: aligned with the MILP objective weights — see limitations.</p></div></div>
  </div>
  <div class="grid g2" style="margin-top:16px">
    <div class="card"><div class="h"><h3>Paired significance (per scenario)</h3></div><div class="b"><table><tr><th>Comparison</th><th>Mean Δ</th><th>W / T / L</th><th>Wilcoxon p</th></tr>
      ${Object.entries(T).map(([k,t])=>`<tr><td class="mono">${k}</td><td>${(t.mean_diff>=0?"+":"")+t.mean_diff.toFixed(3)}</td><td>${t.wins} / ${t.ties} / ${t.losses}</td><td>${t.wilcoxon_p}</td></tr>`).join("")}</table>
      <p class="small muted">Wilcoxon signed-rank, zero differences split. n = ${e.scenarios.length}. Small n: treat p-values as indicative.</p></div></div>
    <div class="card"><div class="h"><h3>Weighted coverage by stock level</h3></div><div class="b"><table><tr><th>Stock / demand</th>${pols.map(p=>`<th>${lab[p]}</th>`).join("")}</tr>
      ${Object.entries(e.allocation_summary.weighted_coverage_by_scarcity).map(([s,v])=>`<tr><td>${(+s*100).toFixed(0)}%</td>${pols.map(p=>`<td>${pct(v[p])}</td>`).join("")}</tr>`).join("")}</table>
      <h4 style="margin:14px 0 6px">Verifier violations in raw policy output (all scenarios)</h4>
      <table><tr><th>Policy</th>${Object.keys(P.fcfs.total_violations).map(k=>`<th>${k}</th>`).join("")}</tr>${["fcfs","greedy","milp"].map(p=>`<tr><td>${lab[p]}</td>${Object.values(P[p].total_violations).map(v=>`<td>${v}</td>`).join("")}</tr>`).join("")}</table></div></div>
  </div>
  <div class="card" style="margin-top:16px"><div class="h"><h3>Per-scenario results</h3></div><div class="scroll"><table><tr><th>Scenario</th><th>Seed</th><th>Stock</th><th>Flood</th><th>Incidents</th>
    ${["fcfs","greedy","milp","milp_gt_triage"].map(p=>`<th>${lab[p]}<br>crit / weighted</th>`).join("")}<th>MILP ms</th><th>Agent run</th></tr>
    ${e.scenarios.map(s=>`<tr><td>${s.scenario}</td><td>${s.seed}</td><td>${(s.scarcity*100).toFixed(0)}%</td><td>${s.flood}</td><td>${s.n_incidents}</td>
      ${["fcfs","greedy","milp","milp_gt_triage"].map(p=>`<td>${pct(s.policies[p].critical_coverage)} / ${pct(s.policies[p].weighted_coverage)}</td>`).join("")}
      <td>${s.policies.milp.solve_ms.toFixed(1)}</td><td><span class="pill ${s.agent_pipeline.status==="completed"?"ok":"bad"}">${s.agent_pipeline.status}</span> ${s.agent_pipeline.ms} ms</td></tr>`).join("")}</table></div></div>
  <div class="grid g2" style="margin-top:16px">
    <div class="card"><div class="h"><h3>Triage extraction (rule-based)</h3></div><div class="b"><table><tr><th>Metric</th><th>Hand-written held-out (n=${tri.heldout_handwritten.n})</th><th>Generated (n=${tri.generated_in_distribution.n})</th></tr>
      ${["needs_f1","needs_precision","needs_recall","vulns_f1","hazards_f1","people_exact","location_acc","priority_class_acc"].map(k=>`<tr><td class="mono">${k}</td><td>${tri.heldout_handwritten[k].toFixed(3)}</td><td>${tri.generated_in_distribution[k].toFixed(3)}</td></tr>`).join("")}</table>
      <p class="small muted">Generated messages share templates with the generator, so they overstate accuracy; the held-out column is the honest estimate.</p>
      <h4 style="margin:12px 0 6px">Duplicate detection</h4><p class="small" style="margin:0">Pairwise precision ${e.dedupe.precision.toFixed(3)}, recall ${e.dedupe.recall.toFixed(3)}, F1 ${e.dedupe.f1.toFixed(3)} (TP ${e.dedupe.pairs.tp}, FP ${e.dedupe.pairs.fp}, FN ${e.dedupe.pairs.fn}).</p></div></div>
    <div class="card"><div class="h"><h3>Fault injection &amp; recovery</h3></div><div class="scroll"><table><tr><th>Case</th><th>Seed</th><th>Status</th><th>Recovered from</th><th>Final violations</th></tr>
      ${e.faults.map(f=>`<tr><td class="mono">${f.case}</td><td>${f.seed}</td><td><span class="pill ${f.status==="completed"?"ok":"bad"}">${f.status}</span></td><td class="small">${esc(f.failed_steps.join(", ")||(f.data_fixes?`${f.data_fixes} data fixes`:"–"))}</td><td>${f.final_plan_violations}</td></tr>`).join("")}</table></div></div>
  </div>
  <div class="card" style="margin-top:16px"><div class="h"><h3>Failure analysis · held-out triage errors</h3></div><div class="b"><ul class="small" style="margin:0;padding-left:18px;line-height:1.8">
    ${tri.heldout_handwritten.errors.map(x=>`<li>“${esc(x.text)}” — predicted <b>${esc(x.pred.needs.join(", ")||"none")}</b> (${x.pred.cls}, ${x.pred.people} ppl), expected <b>${esc(x.gt.needs.join(", "))}</b> (${x.gt.cls}, ${x.gt.people} ppl)</li>`).join("")}</ul></div></div>`;
}
async function rerunEval(){
  const b = $("#evalBtn"); b.disabled = true; b.innerHTML = '<span class="spin"></span> Running…';
  try { await api("/api/eval/run", {method:"POST"}); await loadEval(); loadOverviewKpis(); } catch(e){ alert(e.message); }
  b.disabled = false; b.textContent = "Re-run evaluation";
}

// ---------------- runs
async function loadRuns(){
  const rs = await api("/api/runs");
  $("#runsTable").innerHTML = rs.length ? `<table><tr><th>Run</th><th>Scenario</th><th>Status</th><th>Created</th><th></th></tr>${rs.map(r=>
    `<tr><td class="mono">${r.id}</td><td>${esc(r.title)}</td><td>${statusPill(r.status)}</td><td class="small muted">${new Date(r.created*1000).toLocaleString()}</td><td><a href="#console/${r.id}" onclick="setTimeout(()=>openRun('${r.id}'),0)">Open →</a></td></tr>`).join("")}</table>`
    : '<div class="empty">No runs yet.</div>';
}

boot();
