"use strict";
/* Officer workbench - vanilla JS, no build step. All dynamic text goes through esc() or textContent. */
const $ = (s, r = document) => r.querySelector(s);
const view = $("#view");
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const inr = n => n == null ? "-" : "INR " + Number(n).toLocaleString("en-IN", { maximumFractionDigits: 0 });
const fmtT = t => t ? new Date(t * 1000).toLocaleString() : "-";
const fmtDur = s => s == null ? "-" : s < 90 ? s.toFixed(1) + " s" : s < 5400 ? (s / 60).toFixed(1) + " min" : (s / 3600).toFixed(1) + " h";
const token = () => localStorage.getItem("wbtoken");
let timer = null;

const officerEl = $("#officer");
officerEl.value = localStorage.getItem("officer") || "";
officerEl.addEventListener("input", () => localStorage.setItem("officer", officerEl.value.trim()));
const officer = () => officerEl.value.trim();

function toast(m) { const t = $("#toast"); t.textContent = m; t.classList.add("show"); setTimeout(() => t.classList.remove("show"), 3200); }

async function api(path, opts = {}) {
  const h = Object.assign({}, opts.headers || {});
  if (token()) h.Authorization = "Bearer " + token();
  if (opts.json) { h["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, Object.assign({}, opts, { headers: h }));
  if (r.status === 401) { const t = prompt("Workbench token"); if (t) { localStorage.setItem("wbtoken", t); return api(path, opts); } }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || data));
  return data;
}
const chip = (d, extra = "") => `<span class="chip ${esc(d)} ${extra}">${esc(d)}</span>`;

/* ----------------------------------------------------------------- router */
function route() {
  clearInterval(timer);
  const h = location.hash.replace(/^#\//, "") || "queue";
  const [name, arg] = h.split("/");
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("on", a.dataset.nav === name || (name === "claim" && a.dataset.nav === "queue")));
  ({ queue: viewQueue, upload: viewUpload, metrics: viewMetrics, audit: viewAudit, claim: () => viewClaim(arg) }[name] || viewQueue)();
}
window.addEventListener("hashchange", route);

/* ----------------------------------------------------------------- queue */
let qFilter = "all";
async function viewQueue() {
  view.innerHTML = `<h1>Claims queue</h1><div class="filters" id="filters"></div><div class="card"><table id="qt"></table></div>`;
  const filters = [["all", "All"], ["review", "Needs my review"], ["query", "Query / flagged"], ["processing", "Processing"], ["done", "Reviewed"], ["failed", "Failed"]];
  $("#filters").innerHTML = filters.map(([k, l]) => `<button data-f="${k}" class="${qFilter === k ? "on" : ""}">${l}</button>`).join("");
  $("#filters").onclick = e => { if (e.target.dataset.f) { qFilter = e.target.dataset.f; viewQueue(); } };
  const draw = async () => {
    let rows = await api("/api/claims");
    rows = rows.filter(r => ({
      all: true, review: r.status === "ready" && r.review_status === "pending",
      query: r.decision === "query" || r.fraud_flags.length, processing: ["queued", "processing"].includes(r.status),
      done: ["approved", "overridden"].includes(r.review_status), failed: r.status === "failed"
    }[qFilter]));
    // flagged / query first, then oldest: officers should see the risky ones first
    rows.sort((a, b) => ((b.fraud_flags.length > 0) - (a.fraud_flags.length > 0)) || a.created_at - b.created_at);
    $("#qt").innerHTML = `<tr><th>Claim</th><th>Policy</th><th>Type</th><th>Status</th><th>Proposed</th><th class="num">Payable</th><th>Flags</th><th>Review</th><th>Received</th></tr>` +
      (rows.map(r => `<tr class="click" data-id="${esc(r.claim_id)}"><td><b>${esc(r.claim_id)}</b></td><td>${esc(r.policy_number)}</td>
        <td>${r.claim_type === "daycare" ? "day-care" : r.claim_type ? "inpatient" : "-"}</td>
        <td>${r.status === "ready" ? "ready" : `${esc(r.status)} <div class="bar"><i style="width:${Math.round((r.progress || 0) * 100)}%"></i></div><span class="reason">${esc(r.stage || "")}</span>`}${r.error ? `<div class="reason" style="color:var(--bad)">${esc(r.error)}</div>` : ""}</td>
        <td>${r.decision ? chip(r.decision) : "-"}</td><td class="num">${r.payable != null ? inr(r.payable) : "-"}</td>
        <td>${r.fraud_flags.map(f => `<span class="chip flag">${esc(f)}</span>`).join(" ")}</td>
        <td>${r.review_status === "pending" ? (r.status === "ready" ? "<b>pending</b>" : "") : esc(r.review_status) + (r.reviewer ? " by " + esc(r.reviewer) : "")}</td>
        <td>${fmtT(r.created_at)}</td></tr>`).join("") || `<tr><td colspan=9>No claims.</td></tr>`);
    document.querySelectorAll("#qt tr.click").forEach(tr => tr.onclick = () => location.hash = "#/claim/" + tr.dataset.id);
  };
  await draw(); timer = setInterval(draw, 3000);
}

/* ----------------------------------------------------------------- upload */
function viewUpload() {
  view.innerHTML = `<h1>New claim</h1><div class="card" style="max-width:640px">
    <p class="row"><label>Claim ID <input id="cid" placeholder="CLM061"></label><label>Policy number <input id="pol" placeholder="STH2400074"></label></p>
    <p><input type="file" id="files" multiple accept=".pdf,.jpg,.jpeg,.png,.tif,.tiff,.webp"> <span class="reason">bills, discharge summary, prescriptions, reports, ID (PDF or photos)</span></p>
    <button class="primary" id="go">Upload &amp; process</button> <span id="msg" class="reason"></span></div>`;
  $("#go").onclick = async () => {
    const fd = new FormData(); fd.append("claim_id", $("#cid").value.trim()); fd.append("policy_number", $("#pol").value.trim());
    for (const f of $("#files").files) fd.append("files", f);
    if (!$("#files").files.length) return toast("Choose at least one file");
    try { await api("/api/claims", { method: "POST", body: fd }); location.hash = "#/claim/" + $("#cid").value.trim(); } catch (e) { toast(e.message); }
  };
}

/* ----------------------------------------------------------------- claim */
let cur = null, curPage = null, curBox = null;
async function viewClaim(id) {
  view.innerHTML = `<p>Loading ${esc(id)}...</p>`;
  const load = async () => {
    cur = await api("/api/claims/" + encodeURIComponent(id));
    if (["queued", "processing"].includes(cur.status)) { renderProgress(); return false; }
    return true;
  };
  if (!(await load())) { timer = setInterval(async () => { if (await load()) { clearInterval(timer); renderClaim(); } }, 1500); return; }
  renderClaim();
}
function renderProgress() {
  view.innerHTML = `<h1>${esc(cur.claim_id)} <span class="chip proc">${esc(cur.status)}</span></h1><div class="card"><div class="bar" style="height:10px"><i style="width:${Math.round((cur.progress || 0) * 100)}%"></i></div>
    <p>${esc(cur.stage || "")} &middot; files ${cur.files_done}/${cur.files_total} &middot; attempt ${cur.attempts}</p></div>`;
  if (cur.status === "failed") view.innerHTML += `<div class="card">${esc(cur.error)}</div>`;
}
function srcLink(src, label) {
  if (!src) return "";
  return `<span class="src" data-page="${esc(src.page_id)}" data-bbox="${esc(JSON.stringify(src.bbox))}" title="${esc(src.text || "")}">${esc(label || "source")}</span>`;
}
function wireSrc(root) { root.querySelectorAll(".src").forEach(el => el.onclick = () => focusSrc(el.dataset.page, JSON.parse(el.dataset.bbox))); }
function focusSrc(page, bbox) { curPage = page; curBox = bbox; drawViewer(); const b = $(".box"); if (b) b.scrollIntoView({ block: "center", behavior: "smooth" }); }
function drawViewer() {
  const v = $("#viewer"); if (!v) return;
  const pg = cur.pages.find(p => p.page_id === curPage) || cur.pages[0];
  if (!pg) { v.innerHTML = "<p class='reason'>No page images.</p>"; return; }
  const dt = id => (cur.extraction.docs.find(d => d.page_id === id) || {}).doc_type || "";
  let box = "";
  if (curBox && pg.page_id === curPage) { const [x0, y0, x1, y1] = curBox, pad = 4;
    box = `<div class="box" style="left:${(x0 - pad) / pg.width * 100}%;top:${(y0 - pad) / pg.height * 100}%;width:${(x1 - x0 + 2 * pad) / pg.width * 100}%;height:${(y1 - y0 + 2 * pad) / pg.height * 100}%"></div>`; }
  v.innerHTML = `<div class="pages">${cur.pages.map(p => `<button class="${p.page_id === pg.page_id ? "on" : ""}" data-p="${esc(p.page_id)}">${esc(dt(p.page_id) || "page")} &middot; ${esc(p.file)}</button>`).join("")}</div>
    <div class="imgwrap"><img src="${esc(pg.url)}" alt="page">${box}</div>`;
  v.querySelectorAll("[data-p]").forEach(b => b.onclick = () => { curPage = b.dataset.p; curBox = null; drawViewer(); });
}
function renderClaim() {
  const c = cur, r = c.result || {}, adj = c.adjudication || {}, ex = c.extraction || {}, fr = c.fraud || {};
  const eff = c.effective_decision, effp = c.effective_payable;
  curPage = (c.pages[0] || {}).page_id; curBox = null;
  const fields = ex.fields || {};
  const kv = (label, f, name) => `<div class="k">${label}</div><div>${esc(f && f.value != null ? f.value : "-")}${f && f.raw && f.raw !== f.value ? ` <span class="reason">(read as "${esc(f.raw)}")</span>` : ""}${f && f.conf != null ? ` <span class="reason">${Math.round(f.conf * 100)}%</span>` : ""}${name ? `<span class="edit" data-edit="field:${name}">edit</span>` : ""}</div><div>${srcLink(f && f.src, "source")}</div>`;
  const lines = adj.lines || [];
  const lineRows = lines.map((l, i) => `<tr><td>${esc(l.description)} <span class="edit" data-edit="line:${i}">edit</span><div class="reason">${esc(l.category.toLowerCase().replace("_", "-"))}</div></td>
      <td class="num">${Number(l.billed).toLocaleString("en-IN")}</td><td class="num"><b>${Number(l.payable).toLocaleString("en-IN", { maximumFractionDigits: 2 })}</b></td>
      <td class="reason">${esc(l.reason)} ${(l.clauses || []).map(k => `<a href="#" class="cl" data-c="${esc(k)}">[${esc(k)}]</a>`).join(" ")} ${srcLink(l.page_ref, "source")}</td></tr>`).join("");
  const steps = (adj.steps || []).map(s => `<tr><td>${esc(s.description)}</td><td class="num">${s.before.toLocaleString("en-IN")}</td><td class="num">${s.after.toLocaleString("en-IN")}</td><td>${s.clauses.map(k => `<a href="#" class="cl" data-c="${esc(k)}">[${esc(k)}]</a>`).join(" ")}</td></tr>`).join("");
  const flags = (fr.flags || []).map(f => `<div class="flagbox"><b>${esc(f.flag)}</b> <span class="reason">clause ${esc(f.clause)}</span><div>${esc(f.detail)}</div>
      <div>${(f.evidence || []).filter(e => e && e.page_id).map((e, i) => srcLink(e, "evidence " + (i + 1))).join(" ")}</div></div>`).join("");
  const quality = (fr.quality || []).map(q => `<div class="warnbox">${esc(q.type)}: ${esc(q.detail)}</div>`).join("");
  const HI = { patient_name: "Patient", date: "Date", age: "Age", diagnosis: "Diagnosis" };
  const hindi = (ex.hindi || []).map(h => `<div class="card"><h2>Hindi page: ${esc(h.file)} <span class="reason">read by ${esc(h.reader)}, for you to check; not used in the decision</span></h2>
      <div class="kv">${Object.entries(h.fields || {}).map(([k, f]) => `<div class="k">${esc(HI[k] || k)}</div><div lang="hi">${esc(f.value)}</div><div>${srcLink(f.src)}</div>`).join("")}</div>
      <p lang="hi">${h.lines.map(l => `${esc(l.text)} ${srcLink(l.src)}`).join("<br>")}</p></div>`).join("");
  const cites = (r.citations || []).map(k => `<div class="clause"><b>Clause ${esc(k.clause)}</b>${k.source === "overlay" ? " (change request)" : ""}: ${esc(k.quote)}</div>`).join("");
  const ai = r.llm || {}, aiC = ai.clauses || {};
  const labels = Object.entries(ai.line_labels || {}).map(([d, l]) => `<div class="clause"><b>${esc(d)}</b>: looks like ${esc(l.category)} <span class="reason">${(l.citations || []).map(k => `clause ${esc(k.clause)}`).join(", ")}</span></div>`).join("");
  const aiCard = !ai.clauses ? "" : `<div class="card"><h2>Clauses to check <span class="reason">suggested by AI from the diagnosis, procedure and history; not used in the decision; dates are checked by the rules engine</span></h2>
      ${(aiC.relevant || []).map(k => `<div class="clause"><b>Clause ${esc(k.clause)}</b>: &ldquo;${esc(k.quote)}&rdquo;${k.why ? `<div class="reason">AI's reason: ${esc(k.why)}</div>` : ""}</div>`).join("") || (aiC.error ? "" : `<span class="reason">No suggestion.</span>`)}${aiC.error ? `<span class="reason">Not all clauses were checked (${esc(aiC.error)}).</span>` : ""}${labels}</div>`;
  const reviewed = c.review_status !== "pending";
  // M7: claim type (inpatient / day-care) and hospital network status, which the officer can set when it is unknown
  const typeLabel = r.claim_type === "daycare" ? "Day-care" : r.claim_type === "inpatient" ? "Inpatient" : "-";
  const proc = r.procedure_type && r.procedure_type !== "inpatient" ? ` (${esc(r.procedure_type)})` : "";
  const net = c.network == null ? "unknown" : c.network ? "in network" : "non-network";
  const netSrc = { submitted: "as submitted", "network list": "from Starr's network list", officer: "set by officer" }[r.network_source || c.network_source] || "";
  const openItems = (adj.open_items || []).map(t => `<div class="warnbox">${esc(t)}</div>`).join("");
  const typeCard = `<div class="kv" style="margin-top:10px">
      <div class="k">Claim type</div><div><b>${typeLabel}</b>${proc} <span class="reason">rules ${esc(r.rules_version || c.rules_version || "-")}</span></div><div>${srcLink(ex.care_note_src, "day-care note")}</div>
      <div class="k">Hospital</div><div>${esc(r.hospital || ex.hospital || "-")} &middot; <b>${net}</b> <span class="reason">${esc(netSrc)}</span></div>
      <div><select id="netv"><option value="true" ${c.network === 1 ? "selected" : ""}>in network</option><option value="false" ${c.network === 0 ? "selected" : ""}>non-network</option></select>
        <button class="btn alt" id="netgo">${c.network == null ? "Set network status" : "Change"}</button></div></div>${openItems}`;
  view.innerHTML = `
  <div class="row"><h1>${esc(c.claim_id)}</h1> ${chip(eff)} <span class="big">${inr(effp)}</span> <span class="sub">of ${inr(adj.billed)} billed</span>
    <span class="right row"><button class="btn alt" id="push">Push to core</button><button class="btn alt" id="recon">Reconcile</button><button class="btn alt" id="reproc">Re-run</button></span></div>
  <div class="grid"><div class="viewer card"><h2>Source documents</h2><div id="viewer"></div></div>
  <div>
   <div class="card"><h2>Decision</h2>
     <p>${esc(r.explanation || "")}</p>
     <div class="row">${reviewed ? `<span class="chip ${esc(c.review_status)}">${esc(c.review_status)} by ${esc(c.reviewer)}</span>` : `<button class="btn" id="approve">Approve system decision</button><button class="btn alt" id="ovbtn">Override...</button>`}
       <span class="sub">System proposed ${chip(c.decision)} ${inr(c.payable)} &middot; plan ${esc(r.plan || "-")} &middot; type ${esc(typeLabel)}</span></div>
     ${typeCard}
     <div id="ovform" hidden style="margin-top:10px"><div class="row"><select id="ovd">${["approve", "partial", "reject", "query"].map(d => `<option ${d === eff ? "selected" : ""}>${d}</option>`).join("")}</select>
       <label>Payable <input id="ovp" type="number" min="0" value="${effp ?? 0}" style="width:120px"></label></div>
       <textarea id="ovr" placeholder="Reason for override (required, logged)"></textarea><button class="btn danger" id="ovgo">Record override</button></div></div>
   ${flags || quality ? `<div class="card"><h2>Fraud &amp; quality signals</h2>${flags}${quality}</div>` : ""}
   <div class="card"><h2>Extracted fields <span class="reason">click "source" to see where each value was read</span></h2><div class="kv">
     ${kv("Patient", fields.patient_name, "patient_name")}${kv("Admission", fields.admission_date, "admission_date")}${kv("Discharge", fields.discharge_date, "discharge_date")}${kv("Diagnosis", fields.diagnosis, "diagnosis")}
     <div class="k">Total billed</div><div>${inr(fields.total_billed && fields.total_billed.value)} <span class="reason">sum of line items</span></div><div>${(ex.printed_totals || []).map(p => srcLink(p.src, "printed total " + Number(p.value).toLocaleString("en-IN"))).join(" ")}</div>
     <div class="k">Policy</div><div>${esc(c.policy_number)}${c.core ? ` &middot; ${esc(c.core.plan)} &middot; SI ${inr(c.core.sum_insured)} &middot; first start ${esc(c.core.first_policy_start)}` : ""}</div><div></div></div></div>
   ${hindi}
   <div class="card"><h2>Line-by-line payable</h2><table><tr><th>Item</th><th class="num">Billed</th><th class="num">Payable</th><th>Why</th></tr>${lineRows}
     <tr><td><b>Total</b></td><td class="num"><b>${Number(adj.billed || 0).toLocaleString("en-IN")}</b></td><td class="num"><b>${Number(adj.payable || 0).toLocaleString("en-IN")}</b></td><td class="reason">after sub-limits / co-pay below</td></tr></table></div>
   <div class="card"><h2>How the number was reached</h2><table><tr><th>Step</th><th class="num">Before</th><th class="num">After</th><th>Clause</th></tr>${steps || "<tr><td colspan=4>No deductions.</td></tr>"}</table>
     <div id="clauses">${cites}</div></div>
   ${aiCard}
   <div class="card"><h2>Pipeline</h2><div class="steps">${(c.steps || []).map(s => `<span class="step">${esc(s.step)} <b>${Math.round(s.ms)} ms</b></span>`).join("")}</div>
     <p class="reason">cost INR ${(c.cost_inr || 0).toFixed(3)} &middot; attempts ${c.attempts} &middot; files: ${c.files.map(f => esc(f.name)).join(", ")}</p></div>
   <div class="card"><h2>Ask about this claim</h2><div class="chat" id="chat"></div><div class="row"><input id="q" style="flex:1" placeholder="e.g. why was room rent reduced?"><button class="btn" id="ask">Ask</button></div></div>
   <div class="card"><h2>Core system</h2>${c.pushes.map(p => `<div class="audit-row">${esc(p.decision)} INR ${p.payable} &middot; ${esc(p.status)} &middot; ref ${esc(p.reference || "-")} &middot; reconciled: ${esc(p.reconciled || "-")} ${p.last_error ? "&middot; " + esc(p.last_error) : ""}<div class="reason">RequestId ${esc(p.request_id)}</div></div>`).join("") || "<span class='reason'>Not pushed yet.</span>"}</div>
   <div class="card"><h2>Audit trail</h2>${c.audit.map(a => `<div class="audit-row"><span class="t">${fmtT(a.ts)}</span><b>${esc(a.actor)}</b> (${esc(a.actor_type)}) ${esc(a.action)} <span class="reason">${esc(JSON.stringify(a.detail)).slice(0, 300)}</span></div>`).join("")}</div>
  </div></div>`;
  drawViewer(); wireSrc(view);
  view.querySelectorAll(".cl").forEach(a => a.onclick = e => { e.preventDefault(); const k = (r.citations || []).find(x => x.clause === a.dataset.c); toast(k ? `Clause ${k.clause}: ${k.quote}` : "Clause " + a.dataset.c); });
  const need = () => { if (!officer()) { toast("Enter your name (top right) first"); officerEl.focus(); return false; } return true; };
  const act = (sel, fn) => { const el = $(sel); if (el) el.onclick = async () => { try { await fn(); } catch (e) { toast(e.message); } }; };
  act("#approve", async () => { if (!need()) return; await api(`/api/claims/${c.claim_id}/approve`, { method: "POST", json: { officer: officer() } }); toast("Approved"); viewClaim(c.claim_id); });
  act("#ovbtn", async () => { $("#ovform").hidden = !$("#ovform").hidden; });
  act("#ovgo", async () => { if (!need()) return; await api(`/api/claims/${c.claim_id}/override`, { method: "POST", json: { officer: officer(), decision: $("#ovd").value, payable: parseInt($("#ovp").value || "0", 10), reason: $("#ovr").value.trim() } }); toast("Override logged"); viewClaim(c.claim_id); });
  act("#push", async () => { const x = await api(`/api/claims/${c.claim_id}/push?officer=${encodeURIComponent(officer() || "officer")}`, { method: "POST" }); toast("Core: " + x.status + " " + (x.reference || "")); viewClaim(c.claim_id); });
  act("#recon", async () => { const x = await api(`/api/claims/${c.claim_id}/reconcile`, { method: "POST" }); toast("Reconcile: " + x.verdict + (x.problems.length ? " - " + x.problems.join("; ") : "")); viewClaim(c.claim_id); });
  act("#reproc", async () => { await api(`/api/claims/${c.claim_id}/reprocess`, { method: "POST" }); viewClaim(c.claim_id); });
  act("#netgo", async () => {
    if (!need()) return; const reason = prompt("Reason (logged), e.g. 'checked provider list'"); if (!reason) return;
    const x = await api(`/api/claims/${c.claim_id}/network`, { method: "POST", json: { officer: officer(), network: $("#netv").value === "true", reason } });
    toast(`Recomputed: ${x.before.decision} ${x.before.payable} -> ${x.after.decision} ${x.after.payable}`); viewClaim(c.claim_id); });
  view.querySelectorAll("[data-edit]").forEach(el => el.onclick = async () => {
    if (!need()) return; const target = el.dataset.edit; const v = prompt("Corrected value for " + target + (target.startsWith("line:") ? " (amount)" : "")); if (v == null || v === "") return;
    const reason = prompt("Reason for correction (logged)"); if (!reason) return;
    try { const x = await api(`/api/claims/${c.claim_id}/correct`, { method: "POST", json: { officer: officer(), target, value: target.startsWith("line:") ? parseFloat(v) : v, reason } }); toast(`Recomputed: ${x.before.decision} ${x.before.payable} -> ${x.after.decision} ${x.after.payable}`); viewClaim(c.claim_id); } catch (e) { toast(e.message); }
  });
  const chat = $("#chat"); api(`/api/claims/${c.claim_id}/chat`).then(h => { chat.innerHTML = h.map(m => `<div class="msg ${m.role === "user" ? "u" : ""}">${m.role === "user" ? "You: " : ""}${esc(m.content)}</div>`).join(""); });
  $("#ask").onclick = async () => { const q = $("#q").value.trim(); if (!q) return; $("#q").value = "";
    chat.innerHTML += `<div class="msg u">You: ${esc(q)}</div>`;
    try { const a = await api(`/api/claims/${c.claim_id}/chat`, { method: "POST", json: { question: q, officer: officer() || "officer" } }); chat.innerHTML += `<div class="msg">${esc(a.answer)}</div>`; chat.scrollTop = 1e6; } catch (e) { toast(e.message); } };
}

/* ----------------------------------------------------------------- metrics */
async function viewMetrics() {
  const m = await api("/api/metrics");
  const T = (l, v) => `<div class="tile"><div class="v">${v}</div><div class="l">${l}</div></div>`;
  const pct = x => x == null ? "-" : Math.round(x * 100) + "%";
  view.innerHTML = `<h1>Turnaround &amp; quality</h1><div class="tiles">
    ${T("Claims received", m.claims_total)}${T("Awaiting officer", m.pending_officer_review)}
    ${T("Copilot processing - median", fmtDur(m.processing_seconds.median))}${T("Copilot processing - p90", fmtDur(m.processing_seconds.p90))}
    ${T("Receipt to officer decision - median", fmtDur(m.end_to_end_seconds.median))}${T("Officer review time - median", fmtDur(m.officer_review_seconds.median))}
    ${T("Accepted unchanged", pct(m.accept_rate))}${T("Overridden", pct(m.override_rate))}${T("Cost per claim", m.cost_inr_per_claim == null ? "-" : "INR " + m.cost_inr_per_claim.toFixed(3))}
    ${T("Baseline turnaround", m.baseline_turnaround_days + " days")}</div>
   <div class="grid" style="grid-template-columns:1fr 1fr"><div class="card"><h2>Decisions proposed</h2>${Object.entries(m.by_decision).map(([k, v]) => `<p>${chip(k)} ${v}</p>`).join("") || "-"}
     <h2>Fraud flags raised</h2>${Object.entries(m.fraud_flag_counts).map(([k, v]) => `<p><span class="chip flag">${esc(k)}</span> ${v}</p>`).join("") || "-"}
     <h2>Core system</h2><p>submitted ${m.core_pushes.submitted} &middot; failed ${m.core_pushes.failed} &middot; reconciled ${m.core_pushes.reconciled_matched} matched / ${m.core_pushes.reconciled_mismatch} mismatched</p></div>
    <div class="card"><h2>Latency per step</h2><table><tr><th>Step</th><th class="num">mean ms</th><th class="num">p90 ms</th><th class="num">n</th></tr>${Object.entries(m.step_latency_ms).map(([k, v]) => `<tr><td>${esc(k)}</td><td class="num">${Math.round(v.mean)}</td><td class="num">${Math.round(v.p90)}</td><td class="num">${v.n}</td></tr>`).join("")}</table></div></div>`;
}

/* ----------------------------------------------------------------- audit */
async function viewAudit() {
  const [rows, ver] = await Promise.all([api("/api/audit?limit=500"), api("/api/audit/verify")]);
  view.innerHTML = `<h1>Audit log</h1><p class="${ver.ok ? "" : "warnbox"}">Hash chain: ${ver.ok ? `intact (${ver.checked} entries verified)` : `BROKEN at entry ${ver.broken_at}`}</p><div class="card">${rows.slice().reverse().map(a => `<div class="audit-row"><span class="t">${fmtT(a.ts)}</span><a href="#/claim/${esc(a.claim_id)}">${esc(a.claim_id || "-")}</a> <b>${esc(a.actor)}</b> (${esc(a.actor_type)}) ${esc(a.action)} <span class="reason">${esc(JSON.stringify(a.detail)).slice(0, 260)}</span></div>`).join("")}</div>`;
}

route();
