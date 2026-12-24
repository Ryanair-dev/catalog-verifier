/* Toolbox > Reorder Analytics. Self-contained: markup is in index.html (#tools-tab-reorder),
   backend in routers/reorder_analytics.py. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const root = $("tools-tab-reorder");
  if (!root) return;
  const esc = (s) => s == null ? "" : String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#039;");
  const int = (v) => v == null ? "—" : Math.round(v).toLocaleString();
  const money = (v) => v == null ? "—" : "$" + Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const STYLE = {
    "Order now": "background:#fee2e2;color:#b91c1c", "Order soon": "background:#fef3c7;color:#92400e",
    "Losing money": "background:#ffedd5;color:#c2410c", "OK": "background:#dcfce7;color:#15803d",
    "Overstocked": "background:#dbeafe;color:#1d4ed8", "No recent sales": "background:#f1f5f9;color:#475569",
  };
  const pill = (s, extra) => `<span style="display:inline-block;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap;${STYLE[s]}">${esc(s)}${extra || ""}</span>`;
  let brandsLoaded = false;

  async function loadBrands() {
    if (brandsLoaded) return;
    try {
      const j = await (await fetch("/api/reorder-analytics/brands")).json();
      $("ro-brands").innerHTML = (j.brands || []).map(b => `<option value="${esc(b)}"></option>`).join("");
      brandsLoaded = (j.brands || []).length > 0;
    } catch (e) { /* the list is only a convenience */ }
  }

  function setMode() {
    const brand = $("ro-mode").value === "brand";
    $("ro-label").textContent = brand ? "Brand (separate several with ;)" : "SKU prefix";
    $("ro-value").placeholder = brand ? "McKesson; McKesson Brand" : "MKS";
    if (brand) { $("ro-value").setAttribute("list", "ro-brands"); loadBrands(); }
    else $("ro-value").removeAttribute("list");
  }

  function show(j) {
    const chips = Object.entries(j.counts).map(([s, n]) => pill(s, ` · ${n}`)).join(" ");
    const th = (t, right) => `<th style="padding:8px 10px;font-size:11px;font-weight:700;color:#6b7480;text-align:${right ? "right" : "left"};white-space:nowrap;border-bottom:1px solid #e2e8f0">${t}</th>`;
    const td = (v, right) => `<td style="padding:8px 10px;font-size:12px;color:#1e293b;text-align:${right ? "right" : "left"};border-bottom:1px solid #f1f5f9;white-space:nowrap">${v}</td>`;
    const rows = j.rows.map(r => `<tr>${td(pill(r.status))}${td(`<strong>${esc(r.sku)}</strong><div title="${esc(r.name)}" style="font-size:11px;color:#6b7480;max-width:230px;overflow:hidden;text-overflow:ellipsis">${esc(r.name)}</div>`)}`
      + td(int(r.d30), 1) + td(int(r.d90), 1) + td(int(r.stock), 1) + td(int(r.cover), 1)
      + td(`<strong>${int(r.units)}</strong><div style="font-size:11px;color:#6b7480">${r.case > 1 ? `${int(r.cases)} case${r.cases === 1 ? "" : "s"} of ${int(r.case)}` : "case size 1"}</div>`, 1)
      + td(money(r.order_cost), 1) + "</tr>").join("");
    $("ro-result").innerHTML = `
      <div style="display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap">
        <div style="font-size:13px;color:#1e293b"><strong>${esc(j.label)}</strong>: ${int(j.to_order)} of ${int(j.sku_count)} SKUs to order, ${money(j.order_cost)} in total</div>
        <a class="btn btn-primary" style="text-decoration:none" href="/api/reorder-analytics/${encodeURIComponent(j.result_id)}/download">Download Excel</a>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:12px">${chips}</div>
      ${j.no_cost ? `<div style="margin-top:10px;font-size:12px;color:#92400e">${int(j.no_cost)} of them have no known cost, so the total is too low.</div>` : ""}
      ${rows ? `<div style="overflow-x:auto;margin-top:12px"><table style="width:100%;border-collapse:collapse"><thead><tr>${th("Status")}${th("SKU")}${th("30d sales", 1)}${th("90d sales", 1)}${th("Total stock", 1)}${th("Days of cover", 1)}${th("Order units", 1)}${th("Cost", 1)}</tr></thead><tbody>${rows}</tbody></table></div>
        ${j.to_order > j.rows.length ? `<div style="margin-top:8px;font-size:12px;color:#6b7480">Showing the first ${j.rows.length}. The Excel file has all of them.</div>` : ""}`
      : `<div style="margin-top:12px;font-size:12px;color:#6b7480">Nothing needs ordering with these settings. The Excel file lists every SKU.</div>`}`;
    $("ro-result").classList.remove("hidden");
  }

  async function run() {
    const btn = $("ro-run"), err = $("ro-error"), prog = $("ro-progress");
    err.classList.add("hidden");
    if (!$("ro-value").value.trim()) { err.textContent = "Enter a SKU prefix or a brand."; err.classList.remove("hidden"); return; }
    btn.disabled = true; btn.textContent = "Running…";
    $("ro-result").classList.add("hidden");
    const t0 = Date.now();
    const tick = () => { prog.textContent = `Reading sales, stock and open POs… ${Math.round((Date.now() - t0) / 1000)}s (usually about 30s)`; };
    tick(); prog.classList.remove("hidden");
    const timer = setInterval(tick, 1000);
    try {
      const r = await fetch("/api/reorder-analytics/run", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: $("ro-mode").value, value: $("ro-value").value, lead_days: $("ro-lead").value, hold_days: $("ro-hold").value, basis: $("ro-basis").value }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      show(j);
    } catch (e) { err.textContent = e.message; err.classList.remove("hidden"); }
    clearInterval(timer); prog.classList.add("hidden");
    btn.disabled = false; btn.textContent = "Run Report";
  }

  $("ro-mode").addEventListener("change", () => { $("ro-value").value = ""; setMode(); });
  $("ro-run").addEventListener("click", run);
  $("ro-value").addEventListener("keydown", (e) => { if (e.key === "Enter" && !$("ro-run").disabled) run(); });
  setMode();
})();
