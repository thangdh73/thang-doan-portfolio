/* Due-diligence workflow pilot — page logic. All data stays in this browser (localStorage). */
(function () {
  "use strict";
  const KEY = "ddPilot.store.v0.1";
  const LABELS = { "01": "01 Seller input", "02": "02 Input QC", GATE_A: "Gate A", "03": "03 Buyer check", GATE_B: "Gate B", "04": "04 Handover" };
  const STATE_CLASS = { Done: "ok", "Awaiting review": "wait", Blocked: "bad", "Needs rerun": "rerun", Returned: "rerun", Running: "wait", Ready: "ready", "Not started": "idle", Superseded: "idle" };
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  let DD, store, current = null;

  function save() { try { localStorage.setItem(KEY, JSON.stringify(store)); } catch (e) { toast("Could not save to this browser's storage."); } }
  function load() { try { const s = JSON.parse(localStorage.getItem(KEY) || "null"); return s && s.projects ? s : DD.newStore(); } catch (e) { return DD.newStore(); } }
  function reviewer() { const v = $("dd-reviewer").value.trim() || "Reviewer"; try { localStorage.setItem(KEY + ".reviewer", v); } catch (e) {} return v; }
  let toastTimer = null;
  function toast(msg) { const n = $("dd-toast"); n.textContent = msg; n.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { n.hidden = true; }, 8000); }
  const TAB_FOR = { "01": "t01", "02": "t02", GATE_A: "tga", "03": "t03", GATE_B: "tgb", "04": "t04" };
  function nextTab() { const s = DD.summary(store, current); return s.next.node ? TAB_FOR[s.next.node] : "t04"; }
  function table(head, rows) {
    return `<div class="dd-tablewrap"><table class="dd-table"><thead><tr>${head.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows
      .map((r) => `<tr>${r.map((c) => `<td>${esc(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  }

  // ------------------------------------------------------------------ projects
  function refreshProjects() {
    const ids = Object.keys(store.projects);
    $("dd-project").innerHTML = ids.length ? ids.map((id) => `<option value="${esc(id)}"${id === current ? " selected" : ""}>${esc(id)}</option>`).join("") : "<option value=''>(none)</option>";
    if (!ids.includes(current)) current = ids[0] || null;
  }
  async function loadSample(name) {
    const id = `alpha-${name.replace(/^alpha-/, "").toLowerCase().replace(/_/g, "-")}`.slice(0, 40);
    if (!store.projects[id]) DD.createProject(store, { id, asset: "Alpha (synthetic)", wells: "A-1, A-2, A-3", objective: "Does production history support the seller's decline?", effectiveDate: "2024-01-01", reportingBasis: "PRMS_2018", reviewer: reviewer() });
    current = id;
    if (name === "alpha-revised-profile") { // show a version change: load the complete case first, approve Gate A, then the revision
      await loadFromUrl("alpha-complete");
      const s = DD.summary(store, id);
      if (s.nodes["02"] === "Done" && !DD.gateDecision(DD.project(store, id), s.versionId, "GATE_A")) { DD.decide(store, id, "GATE_A", "approved", reviewer(), "Sample: basis confirmed"); DD.run(store, id); }
    }
    await loadFromUrl(name);
    showTab(nextTab());
  }
  async function loadFromUrl(name) {
    const r = await fetch(`../assets/technical/dd-pilot/${name}.xlsx`);
    if (!r.ok) throw new Error(`Sample not found: ${name}`);
    await loadBuffer(`${name}.xlsx`, await r.arrayBuffer(), "client_data");
  }
  async function loadBuffer(fileName, buf, origin) {
    const info = await DD.loadInput(store, current, fileName, buf, origin, reviewer());
    DD.run(store, current); save(); refreshProjects(); render();
    const vNo = DD.summary(store, current).versionNo;
    toast(info.newVersion ? `Loaded ${fileName} as version ${vNo}.` : `${fileName} is already loaded as version ${vNo}, so nothing changed. Carry on from the next action, or use Delete project to start this case again.`);
  }

  // ------------------------------------------------------------------ render
  function render() {
    refreshProjects();
    $("dd-empty").hidden = !!current; $("dd-app").hidden = !current;
    if (!current) return;
    const p = DD.project(store, current), s = DD.summary(store, current), v = DD.currentVersion(p);
    $("dd-title").textContent = `${p.meta.asset} — ${p.meta.objective}`;
    $("dd-meta").textContent = `Project ${current} · effective date ${p.meta.effectiveDate} · ${p.meta.reportingBasis}` + (s.versionNo ? ` · version ${s.versionNo}` : "");
    $("dd-status").innerHTML = DD.NODES.map((n) => { const st = s.nodes[n] || "Not started"; return `<li class="dd-step dd-step--${STATE_CLASS[st] || "idle"}"><span class="dd-step__name">${esc(LABELS[n])}</span><span class="dd-step__state">${esc(st)}</span></li>`; }).join("");
    $("dd-next").innerHTML = s.next.node ? `Next action · <strong>${esc(LABELS[s.next.node] || s.next.node)}</strong> — ${esc(s.next.action)} <button class="dd-go" data-go="${TAB_FOR[s.next.node]}">Go there →</button>` : `Workflow complete for this version. <button class="dd-go" data-go="t04">Open handover →</button>`;

    // 01
    $("dd-origin").innerHTML = DD.ORIGINS.map((o) => `<option value="${o}"${o === "client_data" ? " selected" : ""}>${o.replace(/_/g, " ")}</option>`).join("");
    $("dd-req").innerHTML = v ? `<h3 class="dd-h3">Data requirements · version ${v.versionNo}</h3>` + table(["ID", "Needed for", "Received", "If missing"], p.requirements[v.versionId].map((r) => [r.id, r.requiredFor, r.received ? "yes" : "no", r.impactIfMissing])) : "";

    // 02
    const fs = v ? p.findings.filter((f) => f.versionId === v.versionId) : [];
    $("dd-findings").innerHTML = !v ? "<p>Load an input first.</p>" : !fs.length ? `<p class="dd-okmsg">No findings: inputs passed QC.</p>` : fs.map((f) => {
      const cls = f.status !== "open" ? "dd-find--done" : f.severity === "blocking" ? "dd-find--bad" : "dd-find--warn";
      const canResolve = f.status === "open" && f.severity === "blocking" && (f.rule === "missing_month" || f.rule === "zero_not_shutin");
      return `<article class="dd-find ${cls}"><p class="dd-find__head"><strong>${esc(f.rule)}</strong> · ${esc(f.affected)} · ${esc(f.severity)} · ${esc(f.status)}</p>
        <p>${esc(f.message)}</p><p class="dd-find__next">Next action: ${esc(f.nextAction)}</p>${f.resolution ? `<p class="dd-find__next">Resolution: ${esc(f.resolution)}</p>` : ""}
        ${canResolve ? `<div class="dd-row"><input class="dd-input" id="note-${f.findingId}" placeholder="Resolution note, e.g. seller confirms shut-in"><button class="btn btn--outline btn--small" data-resolve="${f.findingId}">Resolve — month stays out of the fit</button></div>` : ""}</article>`;
    }).join("");

    // Gate A
    const qcDone = v && s.nodes["02"] === "Done";
    $("dd-ga").innerHTML = !qcDone ? "<p>Available when 02 Input QC is Done.</p>" :
      `<textarea class="dd-input" id="ga-notes" rows="2" placeholder="Notes recorded with your decision"></textarea>
       <div class="dd-row"><button class="btn btn--primary btn--small" data-gate="GATE_A:approved">Approve comparison basis</button>
       <button class="btn btn--outline btn--small" data-gate="GATE_A:returned">Return: fix the input</button></div>` + approvalsHtml(p, v, "GATE_A");

    // 03
    const res = v ? DD.latestResult(p, v.versionId) : null;
    if (res) {
      const o = res.output, t = o.totals;
      $("dd-fc").innerHTML = `<p>Method: <strong>${esc(o.method)}</strong> · category ${esc(o.category)} · basis ${esc(o.basis.join(", "))} · result ${res.resultId}</p>` +
        (o.fit ? `<p>Fit: qi ${o.fit.qi.toFixed(0)} stb/d · Di ${o.fit.di.toFixed(4)} per month · b ${o.fit.b.toFixed(2)} · hold-out error ${o.holdout.mape_pct}% over ${o.holdout.months} months · months excluded: ${esc(o.months_excluded.join(", ") || "none")}</p>` : "") +
        (o.note ? `<p class="dd-warnmsg">${esc(o.note)}</p>` : "") +
        `<div class="dd-kpis"><div><span>Seller ${esc(o.category)}</span><strong>${t.seller.toFixed(3)} MMstb</strong></div><div><span>Buyer check</span><strong>${t.buyer.toFixed(3)} MMstb</strong></div><div><span>Difference</span><strong class="${t.difference < 0 ? "dd-neg" : ""}">${t.difference >= 0 ? "+" : ""}${t.difference.toFixed(3)} (${t.difference_pct >= 0 ? "+" : ""}${t.difference_pct}%)</strong></div></div>`;
      $("dd-bridge").innerHTML = `<h3 class="dd-h3">Seller-to-buyer bridge</h3>` + table(["Item", "Seller", "Buyer", "Unit", "Cause", "Seller source", "Buyer source", "Status"],
        o.bridge.map((b) => [b.item, b.seller, b.buyer, b.unit, b.cause, b.seller_source, b.buyer_source, b.status]));
      drawPlot(o);
    } else { $("dd-fc").innerHTML = "<p>Runs after Gate A is approved.</p>"; $("dd-bridge").innerHTML = ""; $("dd-plot").innerHTML = ""; }

    // Gate B
    const fcDone = v && s.nodes["03"] === "Done";
    $("dd-gb").innerHTML = !fcDone ? "<p>Available when 03 Buyer check is Done.</p>" :
      `<textarea class="dd-input" id="gb-notes" rows="2" placeholder="Notes recorded with your decision"></textarea>
       <div class="dd-row"><label class="dd-field">Hold-out months for a rerun<input type="number" id="gb-hold" min="3" max="18" value="${res.settings.holdout_months}"></label></div>
       <div class="dd-row"><button class="btn btn--primary btn--small" data-gate="GATE_B:accepted">Accept for screening</button>
       <button class="btn btn--outline btn--small" data-gate="GATE_B:rerun">Rerun with this hold-out</button>
       <button class="btn btn--outline btn--small" data-gate="GATE_B:insufficient_evidence">Evidence insufficient</button></div>` + approvalsHtml(p, v, "GATE_B");

    // 04
    const ho = v && s.nodes["04"] === "Done";
    $("dd-ho").innerHTML = !ho ? "<p>Created after Gate B is accepted.</p>" :
      `<p class="dd-okmsg">${esc((p.status[v.versionId]["04"] || {}).next)}</p>
       <p>The pack holds status, comparison, bridge, input traceability (file hash and seller page for every number), findings, questions for the seller, and the full event log. Commercial and legal items are listed as Not assessed.</p>
       <button class="btn btn--primary btn--small" id="dd-download">Download handover pack (.xlsx)</button>`;

    // History
    $("dd-hist").innerHTML = `<h3 class="dd-h3">Versions</h3>` + table(["Version", "Status", "File", "Origin", "Created"],
      p.versions.map((x) => { const f = p.files.find((y) => y.fileId === x.fileId); return [x.versionNo, x.status, f.name, f.origin, x.createdAt]; })) +
      `<h3 class="dd-h3">Events</h3>` + table(["When", "Version", "Node", "Event", "By", "Evidence"],
      p.events.slice().reverse().map((e) => [e.at, (p.versions.find((x) => x.versionId === e.versionId) || {}).versionNo || "", e.node, e.event, e.by, e.evidence]));
  }

  function approvalsHtml(p, v, gate) {
    const a = p.approvals.filter((x) => x.versionId === v.versionId && x.gate === gate);
    return a.length ? `<h3 class="dd-h3">Decisions on this version</h3>` + table(["When", "Decision", "Reviewer", "Notes"], a.map((x) => [x.at, x.decision, x.reviewer, x.notes])) : "";
  }

  function drawPlot(o) {
    if (!window.Plotly) { $("dd-plot").textContent = "Chart library not loaded."; return; }
    const x = o.comparison.map((r) => String(r.year));
    Plotly.react("dd-plot", [
      { x, y: o.comparison.map((r) => r.seller), name: `Seller ${o.category}`, mode: "lines+markers", line: { color: "#d4a853", width: 2 } },
      { x, y: o.comparison.map((r) => r.buyer), name: o.method === "decline fit" ? "Buyer check (decline fit)" : "Illustrative sensitivity", mode: "lines+markers", line: { color: "#2dd4bf", width: 2 } },
    ], { paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", font: { color: "#e8eaed", family: "DM Sans, sans-serif" },
      margin: { l: 60, r: 20, t: 30, b: 50 }, height: 340, legend: { orientation: "h", y: 1.12 },
      xaxis: { title: "Year", gridcolor: "#334155", type: "category" }, yaxis: { title: "Oil, MMstb per year", gridcolor: "#334155", rangemode: "tozero" } },
      { displaylogo: false, responsive: true });
  }

  function showTab(id) {
    document.querySelectorAll(".dd-tabs [role=tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === id)));
    document.querySelectorAll(".dd-panel").forEach((pnl) => (pnl.hidden = pnl.id !== id));
    if (id === "t03" && window.Plotly && $("dd-plot").data) Plotly.Plots.resize("dd-plot");
  }

  // ------------------------------------------------------------------ events
  function wire() {
    $("dd-project").addEventListener("change", (e) => { current = e.target.value || null; render(); });
    $("dd-reviewer").value = localStorage.getItem(KEY + ".reviewer") || "Reviewer";
    $("dd-new").addEventListener("click", () => { $("dd-new-form").hidden = false; });
    $("dd-new-cancel").addEventListener("click", () => { $("dd-new-form").hidden = true; });
    $("dd-new-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const d = Object.fromEntries(new FormData(e.target).entries());
      if (store.projects[d.id]) { toast("That project ID already exists."); return; }
      DD.createProject(store, { ...d, reviewer: reviewer() }); current = d.id; save();
      $("dd-new-form").hidden = true; render(); showTab("t01");
    });
    $("dd-export").addEventListener("click", () => {
      const blob = new Blob([JSON.stringify(store, null, 1)], { type: "application/json" });
      const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(blob), download: "dd-pilot-projects.json" }); a.click(); URL.revokeObjectURL(a.href);
    });
    $("dd-import").addEventListener("change", async (e) => {
      const f = e.target.files[0]; if (!f) return;
      try { const s = JSON.parse(await f.text()); if (!s.projects) throw new Error(); Object.assign(store.projects, s.projects); save(); current = Object.keys(s.projects)[0]; render(); toast("Projects imported."); }
      catch (err) { toast("That file is not a pilot export."); }
      e.target.value = "";
    });
    $("dd-delete").addEventListener("click", () => {
      if (!current || !confirm(`Delete project ${current} from this browser?`)) return;
      delete store.projects[current]; current = Object.keys(store.projects)[0] || null; save(); render(); toast("Project deleted. Load a sample to start again.");
    });
    $("dd-reset").addEventListener("click", () => {
      if (!confirm("Delete all pilot projects stored in this browser?")) return;
      store = DD.newStore(); current = null; save(); render();
    });
    document.querySelectorAll("[data-sample]").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); loadSample(a.dataset.sample).catch((err) => toast(err.message)); }));
    $("dd-sample").addEventListener("change", (e) => { if (e.target.value) loadSample(e.target.value).catch((err) => toast(err.message)); e.target.value = ""; });
    $("dd-load").addEventListener("click", async () => {
      const f = $("dd-file").files[0];
      if (!current) { toast("Create a project first."); return; }
      if (!f) { toast("Choose an .xlsx file first."); return; }
      try { await loadBuffer(f.name, await f.arrayBuffer(), $("dd-origin").value); showTab(nextTab()); }
      catch (err) { toast(`Could not read the file: ${err.message}`); }
    });
    document.querySelector(".dd-tabs").addEventListener("click", (e) => { const b = e.target.closest("[role=tab]"); if (b) showTab(b.dataset.tab); });
    document.addEventListener("click", (e) => {
      const go = e.target.closest("[data-go]");
      if (go) { showTab(go.dataset.go); return; }
      const r = e.target.closest("[data-resolve]");
      if (r) {
        const id = Number(r.dataset.resolve), note = ($(`note-${id}`).value || "").trim();
        if (!note) { toast("Add a resolution note first."); return; }
        DD.resolve(store, current, id, reviewer(), note); DD.run(store, current); save(); render(); return;
      }
      const g = e.target.closest("[data-gate]");
      if (g) {
        const [gate, decision] = g.dataset.gate.split(":");
        const notes = (($(gate === "GATE_A" ? "ga-notes" : "gb-notes") || {}).value || "").trim();
        try {
          DD.decide(store, current, gate, decision, reviewer(), notes);
          const settings = gate === "GATE_B" && decision === "rerun" ? { holdout_months: Number($("gb-hold").value) || 6 } : undefined;
          DD.run(store, current); if (settings) DD.run(store, current, { settings });
          save(); render();
          showTab(gate === "GATE_A" ? (decision === "approved" ? "t03" : "t01") : decision === "rerun" ? "t03" : "t04");
        } catch (err) { toast(err.message); }
        return;
      }
      if (e.target.id === "dd-download") {
        const v = DD.currentVersion(DD.project(store, current));
        XLSX.writeFile(DD.handoverWorkbook(store, current), `handover_${current}_v${v.versionNo}.xlsx`);
      }
    });
  }

  function start() {
    DD = window.DDEngine; DD.setXLSX(window.XLSX);
    store = load(); current = Object.keys(store.projects)[0] || null;
    wire(); render();
    const q = new URLSearchParams(location.search).get("sample");
    if (q) loadSample(q).catch((err) => toast(err.message));
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
