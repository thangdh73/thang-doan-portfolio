/*
 * Due-diligence pilot engine (v0.1) — runs entirely in the browser.
 * Port of the Python pilot: nodes 01–04, Gates A and B, versions, stale marking, audit events.
 * Rules: Python-style checks only report; nothing is silently overwritten; approvals belong to one version;
 * review work product is never input; missing is not zero.
 * Works in the browser (window.DDEngine) and in Node (module.exports) for tests.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.DDEngine = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const NODES = ["01", "02", "GATE_A", "03", "GATE_B", "04"];
  const ORIGINS = ["client_data", "client_interpretation", "third_party", "review_work_product", "reference", "unknown"];
  const INPUT_ORIGINS = new Set(["client_data", "client_interpretation"]);
  const VOLUME_UNITS = { stb: 1e-6, Mstb: 1e-3, MMstb: 1.0, m3: 6.28981 / 1e6 }; // to MMstb
  const CATEGORY_ORDER = ["1P", "2P", "3P"];
  const BASIS_VALUES = new Set(["gross_field", "gross_project", "net_wi", "net_entitlement"]);
  const REQUIRED_BASIS_KEYS = ["asset", "effective_date", "volume_basis", "working_interest"];
  const SHEETS = {
    P01_Basis: ["key", "value", "unit", "page"],
    P02_History: ["well", "month", "product", "volume", "unit", "producing_days", "page"],
    P03_Profile: ["year", "product", "volume", "unit", "category", "basis", "page"],
    P03_Reserves: ["category", "product", "volume", "unit", "basis", "effective_date", "page"],
  };
  const REQUIREMENTS = [
    ["P01", "P01_Basis", "every node", "seller reserves report, well list", "stop at node 01"],
    ["P02", "P02_History", "decline check in node 03", "operator production export", "decline check skipped; comparison only"],
    ["P03", "P03_Profile", "seller baseline", "seller forecast workbook", "ask the seller for the numbers"],
  ];
  const DEFAULT_SETTINGS = { model: "arps_hyperbolic", holdout_months: 6, b_bounds: [0.0, 1.0], sensitivity_factor: 0.9, category: "2P" };
  const NOT_ASSESSED = [
    ["C01", "Sales volumes or gross-to-sales conversion"],
    ["C02", "Development schedule and costs"],
    ["C03", "Valuation basis: fiscal terms, price deck, discount rate"],
    ["L01", "Rights and obligations: licence term, transfer consent, facility access, abandonment"],
  ];

  let XLSX = typeof self !== "undefined" && self.XLSX ? self.XLSX : null;
  function setXLSX(x) { XLSX = x; }

  // ------------------------------------------------------------------ utilities
  const now = () => new Date().toISOString().replace(/\.\d+Z$/, "Z");
  function sortKeys(v) {
    if (Array.isArray(v)) return v.map(sortKeys);
    if (v && typeof v === "object") return Object.keys(v).sort().reduce((o, k) => ((o[k] = sortKeys(v[k])), o), {});
    return v;
  }
  const stableJSON = (o) => JSON.stringify(sortKeys(o));
  async function sha256Hex(data) {
    const bytes = typeof data === "string" ? new TextEncoder().encode(data) : new Uint8Array(data);
    const buf = await globalThis.crypto.subtle.digest("SHA-256", bytes);
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  function fnv(str) { let h = 0x811c9dc5; for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; } return h.toString(16); }
  const num = (v) => (v === null || v === undefined || v === "" || isNaN(Number(v)) ? null : Number(v));
  const round = (x, d) => Math.round(x * 10 ** d) / 10 ** d;
  function monthSeq(first, last) {
    let [y, m] = first.split("-").map(Number); const [ly, lm] = last.split("-").map(Number); const out = [];
    while (y < ly || (y === ly && m <= lm)) { out.push(`${y}-${String(m).padStart(2, "0")}`); m++; if (m === 13) { y++; m = 1; } }
    return out;
  }
  const daysIn = (ym) => { const [y, m] = ym.split("-").map(Number); return new Date(Date.UTC(y, m, 0)).getUTCDate(); };
  const printed = (v) => (v === null || v === undefined ? null : String(v));

  // ------------------------------------------------------------------ store
  function newStore() { return { schema: "dd-pilot-v0.1", projects: {} }; }
  function nextId(p, k) { p.seq[k] = (p.seq[k] || 0) + 1; return p.seq[k]; }
  function event(p, versionId, node, ev, by = "system", evidence = "") {
    p.events.push({ id: nextId(p, "event"), at: now(), versionId, node, event: ev, by, evidence });
  }
  function createProject(store, meta) {
    if (store.projects[meta.id]) return store.projects[meta.id];
    const p = { meta: { ...meta, template: "v0.1", createdAt: now() }, files: [], versions: [], inputs: {}, requirements: {},
      findings: [], results: [], approvals: [], status: {}, events: [], seq: {} };
    store.projects[meta.id] = p;
    event(p, null, "00", "project created", meta.reviewer);
    return p;
  }
  const project = (store, id) => store.projects[id];
  const currentVersion = (p) => p.versions.filter((v) => v.status === "current").slice(-1)[0] || null;
  function setStatus(p, vid, node, status, next = "") { (p.status[vid] = p.status[vid] || {})[node] = { status, next, at: now() }; }
  const statusOf = (p, vid, node) => ((p.status[vid] || {})[node] || { status: "Not started", next: "" }).status;

  // ------------------------------------------------------------------ node 01: intake
  function readTemplate(arrayBuffer) {
    if (!XLSX) throw new Error("Spreadsheet library not loaded");
    const wb = XLSX.read(arrayBuffer, { type: "array" });
    const out = {};
    for (const [sheet, cols] of Object.entries(SHEETS)) {
      const rows = [];
      const ws = wb.Sheets[sheet];
      if (ws) {
        const aoa = XLSX.utils.sheet_to_json(ws, { header: 1, raw: true, defval: null, blankrows: true });
        const header = (aoa[0] || []).map((h) => (h === null ? "" : String(h).trim()));
        for (let i = 1; i < aoa.length; i++) {
          const rec = {};
          header.forEach((h, j) => { let v = aoa[i][j]; if (typeof v === "string") v = v.trim() || null; rec[h] = v === undefined ? null : v; });
          if (cols.every((c) => rec[c] === null || rec[c] === undefined)) continue;
          rec._row = i + 1;
          rows.push(rec);
        }
      }
      out[sheet] = rows;
    }
    return out;
  }

  async function loadInput(store, pid, fileName, arrayBuffer, origin, by = "user") {
    if (!ORIGINS.includes(origin)) throw new Error(`unknown origin ${origin}`);
    const p = project(store, pid);
    const digest = await sha256Hex(arrayBuffer);
    let file = p.files.find((f) => f.sha256 === digest);
    if (!file) {
      file = { fileId: nextId(p, "file"), name: fileName, size: arrayBuffer.byteLength, sha256: digest, origin, receivedAt: now() };
      p.files.push(file);
      event(p, null, "01", "input received", by, `${fileName} sha256=${digest.slice(0, 12)}`);
    }
    const data = readTemplate(arrayBuffer);
    const content = {};
    for (const [s, rows] of Object.entries(data)) content[s] = rows.map(({ _row, ...r }) => r);
    const inputHash = await sha256Hex(stableJSON({ origin, content }));
    const prev = currentVersion(p);
    if (prev && prev.inputHash === inputHash) return { versionId: prev.versionId, newVersion: false };

    const v = { versionId: nextId(p, "version"), versionNo: prev ? prev.versionNo + 1 : 1, fileId: file.fileId, inputHash, status: "current", createdAt: now() };
    const prevStatus = prev ? { ...(p.status[prev.versionId] || {}) } : {};
    if (prev) prev.status = "superseded";
    p.versions.push(v);
    const rows = [];
    for (const [sheet, recs] of Object.entries(data)) {
      for (const r of recs) {
        let row;
        if (sheet === "P01_Basis") row = { parameter: "basis", item: r.key, product: null, period: null, valuePrinted: printed(r.value), unit: r.unit, category: null, basis: null };
        else if (sheet === "P02_History") row = { parameter: "production", item: r.well, product: r.product, period: String(r.month), valuePrinted: printed(r.volume), unit: r.unit, category: null, basis: null };
        else if (sheet === "P03_Profile") row = { parameter: "forecast", item: "field", product: r.product, period: String(r.year), valuePrinted: printed(r.volume), unit: r.unit, category: r.category, basis: r.basis };
        else row = { parameter: "reserves", item: "field", product: r.product, period: r.effective_date ? String(r.effective_date) : null, valuePrinted: printed(r.volume), unit: r.unit, category: r.category, basis: r.basis };
        row.sheet = sheet; row.rowNo = r._row;
        row.value = sheet === "P01_Basis" ? num(r.value) : num(row.valuePrinted);
        row.page = num(r.page) === null ? null : Math.trunc(num(r.page));
        row.extra = { ...r }; delete row.extra._row;
        rows.push(row);
      }
    }
    p.inputs[v.versionId] = rows;
    p.requirements[v.versionId] = REQUIREMENTS.map(([id, sheet, forWhat, src, impact]) => ({
      id, sheet, requiredFor: forWhat, preferredSource: src, received: data[sheet].length > 0,
      qcStatus: data[sheet].length > 0 ? "not checked" : "missing", impactIfMissing: impact }));
    event(p, v.versionId, "01", `version ${v.versionNo} created`, "system", prev ? `supersedes version ${prev.versionNo}` : "");
    if (prev) event(p, prev.versionId, "01", "marked stale: newer input", "system", `new version ${v.versionNo}`);
    const ok = data.P01_Basis.length > 0;
    setStatus(p, v.versionId, "01", ok ? "Done" : "Blocked", ok ? "" : "Enter P01 scope and basis");
    for (const n of NODES.slice(1)) {
      const was = (prevStatus[n] || {}).status;
      setStatus(p, v.versionId, n, prev && was && was !== "Not started" ? "Needs rerun" : n === "02" && ok ? "Ready" : "Not started",
        prev && was && was !== "Not started" ? "Input changed: run again on the new version" : "");
    }
    if (prev) for (const n of NODES) setStatus(p, prev.versionId, n, "Superseded", `Replaced by version ${v.versionNo}`);
    event(p, v.versionId, "01", "inputs loaded", by, `${rows.length} rows`);
    return { versionId: v.versionId, newVersion: true };
  }

  // ------------------------------------------------------------------ node 02: QC (reports only)
  function qcCheck(p, vid) {
    const f = [];
    const add = (rule, severity, affected, message, nextAction) => f.push({ rule, severity, affected, message, nextAction });
    const v = p.versions.find((x) => x.versionId === vid);
    const file = p.files.find((x) => x.fileId === v.fileId);
    if (!INPUT_ORIGINS.has(file.origin))
      add("origin", "blocking", `file ${file.fileId}`, `File origin is '${file.origin}'; only client data may be used as input.`,
        "Replace with the client's own file, or correct the origin if it was set wrongly.");
    const rows = p.inputs[vid] || [];
    const by = (s) => rows.filter((r) => r.sheet === s);
    for (const r of rows) if (r.page === null) add("page_missing", "blocking", `${r.sheet} row ${r.rowNo}`, "No source page given.", "Add the seller document page for this row.");
    const basis = Object.fromEntries(by("P01_Basis").map((r) => [r.item, r]));
    for (const k of REQUIRED_BASIS_KEYS)
      if (!basis[k] || basis[k].valuePrinted === null || basis[k].valuePrinted === "") add("basis_missing", "blocking", `P01 ${k}`, `P01 item '${k}' is missing.`, `Enter ${k} in P01_Basis.`);
    const p01Basis = basis.volume_basis ? basis.volume_basis.valuePrinted : null;
    if (p01Basis && !BASIS_VALUES.has(p01Basis)) add("basis_value", "blocking", "P01 volume_basis", `Unknown volume basis '${p01Basis}'.`, `Use one of: ${[...BASIS_VALUES].sort().join(", ")}.`);
    for (const s of ["P02_History", "P03_Profile", "P03_Reserves"]) {
      const units = {};
      for (const r of by(s)) {
        if (!(r.unit in VOLUME_UNITS)) add("unit_unknown", "blocking", `${s} row ${r.rowNo}`, `Unit '${r.unit}' is not recognised.`, `Use one of: ${Object.keys(VOLUME_UNITS).join(", ")}.`);
        (units[r.unit] = units[r.unit] || []).push(r.rowNo);
      }
      const keys = Object.keys(units);
      if (keys.length > 1) {
        const main = keys.reduce((a, b) => (units[b].length > units[a].length ? b : a));
        const odd = keys.filter((u) => u !== main).map((u) => `${u}: rows ${units[u].join(", ")}`).join("; ");
        add("unit_mixed", "blocking", s, `${s} mixes units: mostly ${main}, but ${odd}.`, "Confirm the unit printed in the seller document for those rows and correct the entry.");
      }
      for (const r of by(s)) if (r.value === null) add("value_missing", "blocking", `${s} row ${r.rowNo}`, "Volume is blank or not a number.", "Enter the volume as printed, or remove the row.");
    }
    const dupKeys = { P03_Profile: (r) => [r.product, r.period, r.category, r.basis], P03_Reserves: (r) => [r.product, r.category, r.basis], P02_History: (r) => [r.item, r.product, r.period] };
    for (const [s, kf] of Object.entries(dupKeys)) {
      const seen = {};
      for (const r of by(s)) (seen[JSON.stringify(kf(r))] = seen[JSON.stringify(kf(r))] || []).push(r);
      for (const [k, rs] of Object.entries(seen)) if (rs.length > 1) {
        const vals = [...new Set(rs.map((x) => x.valuePrinted))].sort();
        const sev = vals.length > 1 ? "blocking" : "warning";
        add("duplicate", sev, `${s} ${k}`, `Same item entered ${rs.length} times with values ${vals.join(" / ")} (rows ${rs.map((x) => x.rowNo).join(", ")}).`,
          sev === "blocking" ? "Keep the value printed in the seller document and remove the other row." : "Remove the repeated row.");
      }
    }
    const hist = {};
    for (const r of by("P02_History")) { const k = `${r.item}|${r.product}`; (hist[k] = hist[k] || {})[r.period] = r; }
    for (const [k, months] of Object.entries(hist)) {
      const [well, prod] = k.split("|");
      const ms = Object.keys(months).sort();
      for (const m of monthSeq(ms[0], ms[ms.length - 1])) if (!(m in months))
        add("missing_month", "blocking", `${well} ${prod} ${m}`, `No production entry for ${well} in ${m}. Missing is not zero.`, `Add the ${m} volume from the seller's data, or confirm it as a shut-in month.`);
      for (const [m, r] of Object.entries(months)) {
        const pd = r.extra.producing_days;
        if (r.value === 0 && !(pd === 0 || pd === "0"))
          add("zero_not_shutin", "blocking", `${well} ${prod} ${m}`, `${well} shows 0 in ${m} but producing days are '${pd}'. It may be missing data entered as zero.`, "Confirm shut-in (set producing_days to 0) or enter the actual volume.");
      }
    }
    const groups = {};
    for (const r of by("P03_Reserves")) if (r.unit in VOLUME_UNITS && r.value !== null) {
      const g = (groups[`${r.product}|${r.basis}`] = groups[`${r.product}|${r.basis}`] || {});
      if (!(r.category in g)) g[r.category] = r.value * VOLUME_UNITS[r.unit];
    }
    for (const [k, cats] of Object.entries(groups)) {
      const present = CATEGORY_ORDER.filter((c) => c in cats);
      for (let i = 0; i + 1 < present.length; i++) if (cats[present[i]] > cats[present[i + 1]] + 1e-12)
        add("category_order", "blocking", `reserves ${k.replace("|", " ")}`, `${present[i]} (${cats[present[i]].toFixed(3)} MMstb) is larger than ${present[i + 1]} (${cats[present[i + 1]].toFixed(3)} MMstb).`, "Check whether categories were swapped when entered.");
    }
    const profB = [...new Set(by("P03_Profile").map((r) => r.basis).filter(Boolean))].sort();
    const resB = [...new Set(by("P03_Reserves").map((r) => r.basis).filter(Boolean))].sort();
    const all = new Set([p01Basis, ...profB, ...resB].filter(Boolean));
    if (all.size > 1) add("basis_mismatch", "warning", "volume basis", `Volume bases differ: P01=${p01Basis}, profile=${profB.join(",")}, reserves=${resB.join(",")}.`, "Confirm at Gate A which basis is compared; differences are logged as reporting basis, not technical.");
    const halfUnit = (r) => { const s = r.valuePrinted || ""; const dec = s.includes(".") ? s.split(".")[1].length : 0; return 0.5 * 10 ** -dec * VOLUME_UNITS[r.unit]; };
    for (const cat of CATEGORY_ORDER) {
      const prof = by("P03_Profile").filter((r) => r.category === cat && r.unit in VOLUME_UNITS && r.value !== null);
      const res = by("P03_Reserves").filter((r) => r.category === cat && r.unit in VOLUME_UNITS && r.value !== null);
      if (!prof.length || res.length !== 1) continue;
      const pb = new Set(prof.map((r) => r.basis));
      if (pb.size !== 1 || !pb.has(res[0].basis)) continue;
      const total = prof.reduce((a, r) => a + r.value * VOLUME_UNITS[r.unit], 0);
      const stated = res[0].value * VOLUME_UNITS[res[0].unit];
      const tol = prof.reduce((a, r) => a + halfUnit(r), 0) + halfUnit(res[0]);
      if (Math.abs(total - stated) > tol)
        add("profile_vs_reserves", "warning", `${cat} total`, `Sum of ${cat} profile = ${total.toFixed(3)} MMstb, stated ${cat} reserves = ${stated.toFixed(3)} MMstb (difference ${(total - stated >= 0 ? "+" : "") + (total - stated).toFixed(3)}).`, "Raised as a bridge row; ask the seller which figure is correct. Nothing is corrected automatically.");
    }
    const cat = DEFAULT_SETTINGS.category;
    if (!by("P03_Profile").some((r) => r.category === cat && r.value !== null))
      add("profile_missing", "blocking", `P03_Profile ${cat}`, `No ${cat} yearly forecast entered. The seller baseline is the case being tested.`, `Enter the seller's ${cat} yearly profile from the forecast workbook or reserves report.`);
    if (!by("P03_Reserves").length)
      add("reserves_missing", "warning", "P03_Reserves", "No stated 1P/2P/3P reserves: category-order and profile-total checks are skipped.", "Enter the seller's stated reserves from the reserves report summary.");
    const minMonths = DEFAULT_SETTINGS.holdout_months + 6;
    if (!by("P02_History").length)
      add("history_missing", "warning", "P02_History", "No production history: the buyer check will be an illustrative sensitivity only, not an independent forecast.", "Ask for the operator's monthly production by well.");
    else {
      const wells = new Set(by("P02_History").map((r) => r.item)); const per = {};
      for (const r of by("P02_History")) if (r.value) (per[r.period] = per[r.period] || new Set()).add(r.item);
      const usable = Object.values(per).filter((w) => w.size === wells.size).length;
      if (usable < minMonths)
        add("history_short", "warning", "P02_History", `Only ${usable} months have production from every well; the decline check needs at least ${minMonths} (fit plus ${DEFAULT_SETTINGS.holdout_months}-month hold-out). The buyer check will be an illustrative sensitivity only.`, "Ask for a longer production history.");
    }
    const eff = basis.effective_date ? basis.effective_date.valuePrinted : null;
    for (const r of by("P03_Reserves")) if (eff && r.period && String(r.period).slice(0, 10) !== String(eff).slice(0, 10))
      add("effective_date", "warning", `reserves ${r.category}`, `Reserves effective date ${r.period} differs from P01 ${eff}.`, "Confirm at Gate A; compare only on the same date.");
    return f;
  }

  function runQC(p, vid) {
    setStatus(p, vid, "02", "Running");
    for (const x of qcCheck(p, vid)) {
      const exists = p.findings.some((y) => y.versionId === vid && y.node === "02" && y.rule === x.rule && y.affected === x.affected);
      if (!exists) p.findings.push({ findingId: nextId(p, "finding"), versionId: vid, node: "02", status: "open", ...x });
    }
    const blocking = p.findings.filter((y) => y.versionId === vid && y.node === "02" && y.status === "open" && y.severity === "blocking");
    if (blocking.length) {
      setStatus(p, vid, "02", "Blocked", blocking[0].nextAction + (blocking.length > 1 ? ` (+${blocking.length - 1} more)` : ""));
      event(p, vid, "02", "QC blocked", "qc", `${blocking.length} blocking findings`);
      return "Blocked";
    }
    setStatus(p, vid, "02", "Done");
    setStatus(p, vid, "GATE_A", "Awaiting review", "Review the QC report and approve the comparison basis");
    event(p, vid, "02", "QC passed", "qc");
    return "Done";
  }

  // ------------------------------------------------------------------ node 03: decline fit (Levenberg–Marquardt with bounds)
  function arps(t, qi, di, b) { b = Math.max(b, 1e-6); return qi / Math.pow(1 + b * di * t, 1 / b); }
  function solve3(A, y) {
    const M = A.map((r, i) => [...r, y[i]]);
    for (let c = 0; c < 3; c++) {
      let piv = c; for (let r = c + 1; r < 3; r++) if (Math.abs(M[r][c]) > Math.abs(M[piv][c])) piv = r;
      [M[c], M[piv]] = [M[piv], M[c]];
      if (Math.abs(M[c][c]) < 1e-300) return null;
      for (let r = 0; r < 3; r++) if (r !== c) { const k = M[r][c] / M[c][c]; for (let j = c; j < 4; j++) M[r][j] -= k * M[c][j]; }
    }
    return [0, 1, 2].map((i) => M[i][3] / M[i][i]);
  }
  function fitArps(t, q, bBounds = [0, 1]) {
    const lo = [0, 1e-6, bBounds[0]], hi = [q[0] * 10, 2.0, bBounds[1]];
    const clamp = (p) => p.map((x, i) => Math.min(hi[i], Math.max(lo[i], x)));
    const sse = (p) => t.reduce((a, ti, i) => a + (arps(ti, ...p) - q[i]) ** 2, 0);
    const lm = (p0) => {
      let p = clamp(p0), cur = sse(p), lam = 1e-3;
      for (let it = 0; it < 500; it++) {
        const J = t.map((ti) => p.map((pj, j) => { const h = 1e-6 * Math.max(1, Math.abs(pj)); const pp = [...p], pm = [...p]; pp[j] += h; pm[j] -= h; return (arps(ti, ...pp) - arps(ti, ...pm)) / (2 * h); }));
        const r = t.map((ti, i) => arps(ti, ...p) - q[i]);
        const JtJ = [0, 1, 2].map((a) => [0, 1, 2].map((b) => J.reduce((s, row) => s + row[a] * row[b], 0)));
        const Jtr = [0, 1, 2].map((a) => J.reduce((s, row, i) => s + row[a] * r[i], 0));
        let improved = false;
        for (let k = 0; k < 20; k++) {
          const A = JtJ.map((row, i) => row.map((x, j) => (i === j ? x * (1 + lam) + 1e-12 : x)));
          const d = solve3(A, Jtr.map((x) => -x));
          if (!d) { lam *= 10; continue; }
          const pn = clamp(p.map((x, i) => x + d[i]));
          const sn = sse(pn);
          if (sn < cur) { const rel = (cur - sn) / Math.max(cur, 1e-300); p = pn; cur = sn; lam = Math.max(lam / 3, 1e-12); improved = true; if (rel < 1e-14) return { p, sse: cur }; break; }
          lam *= 4;
        }
        if (!improved) break;
      }
      return { p, sse: cur };
    };
    let best = null;
    for (const b0 of [0.2, 0.5, 0.8]) for (const d0 of [0.02, 0.05, 0.1]) {
      const r = lm([q[0], d0, Math.min(hi[2], Math.max(lo[2], b0))]);
      if (!best || r.sse < best.sse) best = r;
    }
    return best.p;
  }

  function fieldRates(rows) {
    const wells = [...new Set(rows.map((r) => r.item))].sort();
    const vol = {};
    for (const r of rows) if (r.value !== null && r.value !== 0) (vol[r.period] = vol[r.period] || {})[r.item] = r.value * VOLUME_UNITS[r.unit] * 1e6;
    const periods = rows.map((r) => r.period).sort();
    const months = monthSeq(periods[0], periods[periods.length - 1]);
    const t = [], q = [], used = [], excluded = [];
    months.forEach((m, i) => {
      if (wells.every((w) => vol[m] && w in vol[m])) { t.push(i); q.push(Object.values(vol[m]).reduce((a, b) => a + b, 0) / daysIn(m)); used.push(m); }
      else excluded.push(m);
    });
    return { t, q, used, excluded, months };
  }

  function runForecast(p, vid, settings) {
    const s = { ...DEFAULT_SETTINGS, ...(settings || {}) };
    setStatus(p, vid, "03", "Running");
    const rows = p.inputs[vid];
    const hist = rows.filter((r) => r.sheet === "P02_History");
    const prof = rows.filter((r) => r.sheet === "P03_Profile" && r.category === s.category);
    const seller = {}; for (const r of prof) seller[Number(r.period)] = r.value * VOLUME_UNITS[r.unit];
    const years = Object.keys(seller).map(Number).sort((a, b) => a - b);
    const out = { category: s.category, unit: "MMstb", basis: [...new Set(prof.map((r) => r.basis))].sort() };
    let buyer = {}, label;
    if (!years.length) throw new Error(`No ${s.category} seller profile to compare against.`);
    const fr = hist.length ? fieldRates(hist) : null;
    if (fr && fr.t.length >= s.holdout_months + 6) {
      const { t, q, used, excluded, months } = fr;
      const h = s.holdout_months;
      const pTrain = fitArps(t.slice(0, -h), q.slice(0, -h), s.b_bounds);
      const tt = t.slice(-h), qq = q.slice(-h);
      const mape = (tt.reduce((a, ti, i) => a + Math.abs(arps(ti, ...pTrain) - qq[i]) / qq[i], 0) / tt.length) * 100;
      const pAll = fitArps(t, q, s.b_bounds);
      let [y, m] = months[months.length - 1].split("-").map(Number);
      const n0 = months.length; let k = 0;
      while (true) {
        m++; if (m === 13) { y++; m = 1; }
        if (y > years[years.length - 1]) break;
        const ym = `${y}-${String(m).padStart(2, "0")}`;
        if (y in seller) buyer[y] = (buyer[y] || 0) + (arps(n0 + k, ...pAll) * daysIn(ym)) / 1e6;
        k++;
      }
      Object.assign(out, { method: "decline fit", fit: { qi: pAll[0], di: pAll[1], b: pAll[2] }, holdout: { months: h, mape_pct: round(mape, 2) }, months_used: used.length, months_excluded: excluded });
      label = "Buyer check (decline fit)";
    } else {
      for (const yr of years) buyer[yr] = seller[yr] * s.sensitivity_factor;
      Object.assign(out, { method: "illustrative sensitivity", factor: s.sensitivity_factor, note: `${hist.length ? "Production history too short for a decline fit" : "No production history"}: seller profile x ${s.sensitivity_factor}, illustrative only, not an independent forecast.` });
      label = "Illustrative sensitivity";
    }
    out.comparison = years.map((yr) => ({ year: yr, seller: round(seller[yr], 4), buyer: round(buyer[yr] || 0, 4), difference: round((buyer[yr] || 0) - seller[yr], 4) }));
    const st = years.reduce((a, yr) => a + seller[yr], 0), bt = years.reduce((a, yr) => a + (buyer[yr] || 0), 0);
    out.totals = { seller: round(st, 4), buyer: round(bt, 4), difference: round(bt - st, 4), difference_pct: st ? round(((bt - st) / st) * 100, 2) : null };
    const bridge = [{ item: `${s.category} forecast ${years[0]}-${years[years.length - 1]}`, seller: round(st, 4), buyer: round(bt, 4), unit: "MMstb", basis: out.basis.join(","),
      cause: "forecast difference (reviewer to assign)", seller_source: prof.length ? `P03_Profile p.${prof[0].page}` : "", buyer_source: label, status: "awaiting review" }];
    for (const f of p.findings.filter((x) => x.versionId === vid && x.node === "02")) {
      if (f.rule === "basis_mismatch") bridge.push({ item: "volume basis", seller: null, buyer: null, unit: "", basis: "", cause: "reporting basis", seller_source: f.message, buyer_source: "", status: "awaiting review" });
      if (f.rule === "profile_vs_reserves") bridge.push({ item: f.affected, seller: null, buyer: null, unit: "MMstb", basis: "", cause: "seller internal inconsistency", seller_source: f.message, buyer_source: "", status: "query to seller" });
    }
    out.bridge = bridge;
    const v = p.versions.find((x) => x.versionId === vid);
    const settingsKey = stableJSON(s);
    let res = p.results.find((r) => r.versionId === vid && r.node === "03" && r.inputHash === v.inputHash && r.settingsKey === settingsKey);
    if (!res) {
      const outJSON = stableJSON(out);
      res = { resultId: nextId(p, "result"), versionId: vid, node: "03", settings: s, settingsKey, output: out, outputHash: fnv(outJSON), inputHash: v.inputHash, code: "forecast v0.1 (js)", createdAt: now() };
      p.results.push(res);
      event(p, vid, "03", "run completed", "forecast v0.1", `result ${res.resultId}, ${out.method}`);
    }
    setStatus(p, vid, "03", "Done");
    setStatus(p, vid, "GATE_B", "Awaiting review", "Review the comparison and bridge, then accept or ask for a rerun");
    return res.resultId;
  }

  // ------------------------------------------------------------------ gates
  const latestResult = (p, vid) => p.results.filter((r) => r.versionId === vid && r.node === "03").slice(-1)[0] || null;
  function gateDecision(p, vid, gate, resultId) {
    const a = p.approvals.filter((x) => x.versionId === vid && x.gate === gate && (resultId === undefined || x.resultId === resultId));
    return a.length ? a[a.length - 1].decision : null;
  }
  function decide(store, pid, gate, decision, reviewer, notes = "") {
    const p = project(store, pid), v = currentVersion(p);
    const need = { GATE_A: "02", GATE_B: "03" }[gate];
    if (statusOf(p, v.versionId, need) !== "Done") throw new Error(`${gate} cannot be decided before node ${need} is Done.`);
    if (!["approved", "returned", "accepted", "rerun", "insufficient_evidence"].includes(decision)) throw new Error(decision);
    const resultId = gate === "GATE_B" ? (latestResult(p, v.versionId) || {}).resultId : undefined;
    p.approvals.push({ approvalId: nextId(p, "approval"), gate, versionId: v.versionId, resultId, decision, reviewer, notes, at: now() });
    event(p, v.versionId, gate, `${gate} ${decision}`, reviewer, notes);
  }
  function resolve(store, pid, findingId, by, note) {
    const p = project(store, pid), f = p.findings.find((x) => x.findingId === findingId);
    f.status = "resolved"; f.resolution = note;
    event(p, f.versionId, f.node, `finding resolved: ${f.rule}`, by, note);
    setStatus(p, currentVersion(p).versionId, "02", "Ready", "Finding resolved: run QC again");
  }

  // ------------------------------------------------------------------ orchestrator
  function run(store, pid, { settings, stopAfter } = {}) {
    const p = project(store, pid), v = currentVersion(p);
    if (!v) return summary(store, pid);
    const vid = v.versionId;
    if (statusOf(p, vid, "02") !== "Done") { if (runQC(p, vid) === "Blocked") return summary(store, pid); }
    if (stopAfter === "02") return summary(store, pid);
    const a = gateDecision(p, vid, "GATE_A");
    if (a === null) { setStatus(p, vid, "GATE_A", "Awaiting review", "Review the QC report and approve the comparison basis"); return summary(store, pid); }
    if (a === "returned") { setStatus(p, vid, "GATE_A", "Returned", "Fix the input and load a new version"); return summary(store, pid); }
    setStatus(p, vid, "GATE_A", "Done");
    const s = { ...DEFAULT_SETTINGS, ...(settings || {}) };
    const last = latestResult(p, vid);
    const rid = statusOf(p, vid, "03") !== "Done" || !last || last.settingsKey !== stableJSON(s) ? runForecast(p, vid, s) : last.resultId;
    if (stopAfter === "03") return summary(store, pid);
    const b = gateDecision(p, vid, "GATE_B", rid);
    if (b === null) { setStatus(p, vid, "GATE_B", "Awaiting review", "Review the comparison and bridge, then accept or ask for a rerun"); return summary(store, pid); }
    if (b === "rerun") { setStatus(p, vid, "03", "Needs rerun", "Run again with the reviewer's settings"); setStatus(p, vid, "GATE_B", "Returned", "Rerun requested"); return summary(store, pid); }
    setStatus(p, vid, "GATE_B", "Done");
    if (b === "insufficient_evidence") { setStatus(p, vid, "04", "Done", "Insufficient evidence for screening; see questions for seller"); return summary(store, pid); }
    if (statusOf(p, vid, "04") !== "Done") {
      const out = p.results.find((r) => r.resultId === rid).output;
      const msg = out.method === "decline fit" ? "Screening ready; valuation not assessed" : "Screening ready (illustrative sensitivity only); valuation not assessed";
      setStatus(p, vid, "04", "Done", msg);
      event(p, vid, "04", "handover ready", "handover", `result ${rid}`);
    }
    return summary(store, pid);
  }

  function summary(store, pid) {
    const p = project(store, pid), v = currentVersion(p);
    if (!v) return { versionNo: null, nodes: {}, next: { node: "01", action: "Upload the seller input template" } };
    const st = p.status[v.versionId] || {};
    const nodes = Object.fromEntries(NODES.map((n) => [n, (st[n] || { status: "Not started" }).status]));
    const n = NODES.find((x) => nodes[x] !== "Done");
    return { versionNo: v.versionNo, versionId: v.versionId, nodes, next: n ? { node: n, action: (st[n] || {}).next || "" } : { node: null, action: "Complete" } };
  }

  // ------------------------------------------------------------------ node 04: handover workbook
  function handoverWorkbook(store, pid) {
    const p = project(store, pid), v = currentVersion(p), f = p.files.find((x) => x.fileId === v.fileId);
    const res = latestResult(p, v.versionId), out = res.output;
    const wb = XLSX.utils.book_new();
    const sheet = (name, aoa) => XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(aoa), name);
    const st = (p.status[v.versionId]["04"] || {}).next || "";
    const status = [["Project", pid], ["Asset", p.meta.asset], ["Case version", v.versionNo], ["Input file", f.name], ["Input SHA-256", f.sha256],
      ["File origin", f.origin], ["Result id", res.resultId], ["Method", out.method], ["Status", st],
      ["Gate A", gateDecision(p, v.versionId, "GATE_A")], ["Gate B", gateDecision(p, v.versionId, "GATE_B", res.resultId)]];
    if (out.holdout) status.push(["Hold-out error (MAPE %)", out.holdout.mape_pct]);
    status.push([], ["Not assessed in v0.1"], ...NOT_ASSESSED.map(([c, t]) => [c, t, "Not assessed"]));
    sheet("Status", status);
    const t = out.totals;
    sheet("Comparison", [["Year", `Seller ${out.category} (MMstb)`, "Buyer check (MMstb)", "Difference (MMstb)", "Basis", "Case version"],
      ...out.comparison.map((r) => [r.year, r.seller, r.buyer, r.difference, out.basis.join(","), v.versionNo]),
      ["Total", t.seller, t.buyer, t.difference, `${t.difference_pct}%`, v.versionNo]]);
    const cols = ["item", "seller", "buyer", "unit", "basis", "cause", "seller_source", "buyer_source", "status"];
    sheet("Bridge", [cols, ...out.bridge.map((b) => cols.map((c) => b[c]))]);
    sheet("Inputs (traceability)", [["Sheet", "Row", "Item", "Product", "Period", "Value as printed", "Unit", "Category", "Basis", "Seller page", "File SHA-256", "Case version"],
      ...p.inputs[v.versionId].map((r) => [r.sheet, r.rowNo, r.item, r.product, r.period, r.valuePrinted, r.unit, r.category, r.basis, r.page, f.sha256.slice(0, 16), v.versionNo])]);
    sheet("Findings", [["Node", "Rule", "Severity", "Affected", "Message", "Next action", "Status"],
      ...p.findings.filter((x) => x.versionId === v.versionId).map((x) => [x.node, x.rule, x.severity, x.affected, x.message, x.nextAction, x.status])]);
    const qs = [["Question", "Why"]];
    for (const b of out.bridge) if (b.status === "query to seller") qs.push([`Which figure is correct: ${b.item}?`, b.seller_source]);
    for (const x of p.findings) if (x.versionId === v.versionId && x.status === "open" && x.severity === "warning") qs.push([x.nextAction, x.message]);
    sheet("Questions for seller", qs);
    sheet("Approvals and events", [["When", "Node", "Event", "By", "Evidence"], ...p.events.map((e) => [e.at, e.node, e.event, e.by, e.evidence])]);
    return wb;
  }

  return { NODES, ORIGINS, VOLUME_UNITS, DEFAULT_SETTINGS, setXLSX, newStore, createProject, project, currentVersion, loadInput, readTemplate,
    qcCheck, run, decide, resolve, summary, latestResult, gateDecision, fitArps, arps, handoverWorkbook, sha256Hex };
});
