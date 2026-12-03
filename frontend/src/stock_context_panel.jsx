import { useEffect, useMemo, useState } from "react";
import { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine } from "recharts";
import { apiFetch } from "./api_client";
import ChartStaleness from "./chart_staleness";
import { nearestRowDate, xTicks, filterBySFWindow } from "./date_utils";
import { TEXT_MUTED } from "./palette";
import { fmtOz, fmtPct, Caption, RowTooltipContent, WindowSelector, ClickLegend, seriesOpacity, FLOW_RELABEL_COLOR, STOCK_REG_COLOR, STOCK_ELIG_COLOR, FLOW_IN_COLOR } from "./stock_flow_shared";

// Stock & Flow Stories #5 (SLV), #6 (implied lease rate), #7 (LBMA London
// vaults). Each is its own stock/series with its own as-of date and lag —
// never summed with COMEX and never implied simultaneous with it.

function useGet(path) {
  const [state, setState] = useState({ data: null, error: null });
  useEffect(() => {
    let alive = true;
    setState({ data: null, error: null });
    apiFetch(path)
      .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
      .then((j) => alive && setState({ data: j.data, error: null }))
      .catch((e) => alive && setState({ data: null, error: e.message }));
    return () => { alive = false; };
  }, [path]);
  return state;
}

function SimpleLine({ rows, lines, fields, pinnedDate, yFmt, height = 220 }) {
  const [clicked, setClicked] = useState(null);
  const snapped = nearestRowDate(rows, pinnedDate);
  return (
    <div>
    <ResponsiveContainer width="100%" height={height}>
      <LineChart data={rows}>
        <CartesianGrid stroke="#232938" />
        <XAxis dataKey="date" ticks={xTicks(rows, 8)} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
        <YAxis tickFormatter={yFmt} domain={["auto", "auto"]} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
        {snapped && <ReferenceLine x={snapped} stroke="#e0a84c" strokeDasharray="3 3" />}
        <Tooltip content={<RowTooltipContent rows={rows} fields={fields} />} />
        {lines.map((l) => <Line key={l.key} dataKey={l.key} stroke={l.color} dot={rows.length < 40} strokeWidth={clicked === l.key ? 4 : 2} strokeOpacity={seriesOpacity(clicked, l.key)} connectNulls={false} isAnimationActive={false} />)}
      </LineChart>
    </ResponsiveContainer>
    <ClickLegend items={lines.map((l) => ({ ...l, fmt: fields.find((f) => f.key === l.key)?.fmt }))} clicked={clicked} onClick={setClicked} rows={rows} pinnedDate={pinnedDate} />
    </div>
  );
}

function SlvSection({ sfWindow, sfCustomStart, sfCustomEnd, pinnedDate }) {
  const { data, error } = useGet("/api/slv/db");
  const rows = useMemo(() => filterBySFWindow((data || []).map((r) => ({ ...r, date: r.as_of_date })), sfWindow, sfCustomStart, sfCustomEnd), [data, sfWindow, sfCustomStart, sfCustomEnd]);
  const fields = [{ key: "ounces", label: "Ounces in trust", color: STOCK_REG_COLOR }, { key: "tonnes", label: "Tonnes", color: TEXT_MUTED, fmt: (v) => (v == null ? "—" : v.toLocaleString()) }];
  if (error) return <div className="comex-error">SLV: {error}</div>;
  if (!data) return <div className="comex-loading">Loading…</div>;
  return (
    <div>
      {rows.length < 2 ? <Caption>Only {rows.length} day(s) persisted so far — ounces in trust accumulate from the first fetch (the page has no history).</Caption>
        : <SimpleLine rows={rows} lines={[{ key: "ounces", color: STOCK_REG_COLOR, label: "Ounces in trust", eli5: "Silver held by the iShares Silver Trust, from the product page. Shown beside COMEX stocks, never added to them." }]} fields={fields} pinnedDate={pinnedDate} yFmt={(v) => `${(v / 1e6).toFixed(0)}M`} />}
      {data.length > 0 && <Caption>Latest {data[data.length - 1].as_of_date}: {fmtOz(data[data.length - 1].ounces)} in the iShares Silver Trust.</Caption>}
      <Caption>Shown beside COMEX stocks, never added to them: SLV metal sits partly in COMEX-approved New York vaults, so a sum would count some of it twice. iShares' figure is trade-date based and can differ slightly from later accounting figures. Silver only (PSLV is in Global Context above).</Caption>
    </div>
  );
}

function LbmaSection({ metal, pinnedDate }) {
  const { data, error } = useGet("/api/lbma-vault/db");
  const [window_, setWindow] = useState("ALL");
  const key = metal === "XAU" ? "gold_oz" : "silver_oz";
  const rows = useMemo(() => filterBySFWindow((data || []).map((r) => ({ ...r, date: r.month })), window_), [data, window_]);
  const fields = [{ key, label: `${metal === "XAU" ? "Gold" : "Silver"} in London vaults`, color: STOCK_ELIG_COLOR }];
  if (error) return <div className="comex-error">LBMA: {error}</div>;
  if (!data) return <div className="comex-loading">Loading…</div>;
  const last = data[data.length - 1];
  return (
    <div>
      <WindowSelector value={window_} onChange={setWindow} windows={["1Y", "ALL"]} />
      {rows.length === 0 ? <Caption>No LBMA vault data yet.</Caption>
        : <SimpleLine rows={rows} lines={[{ key, color: STOCK_ELIG_COLOR, label: `${metal === "XAU" ? "Gold" : "Silver"} in London vaults`, eli5: "Monthly aggregate of metal held in London vaults (LBMA). Published weeks after month end — its own as-of date, not simultaneous with COMEX figures." }]} fields={fields} pinnedDate={pinnedDate && pinnedDate.slice(0, 7)} yFmt={(v) => `${(v / 1e6).toFixed(0)}M`} />}
      {last && <Caption>Latest month: {last.month} — {fmtOz(last[key])}. Monthly, aggregate for all London vaults, published weeks after month end: its own as-of date, never implied simultaneous with the daily COMEX figures.</Caption>}
    </div>
  );
}

function LeaseSection({ metal, sfWindow, sfCustomStart, sfCustomEnd, pinnedDate }) {
  const { data, error } = useGet(`/api/implied-lease/db?metal=${metal}`);
  const rows = useMemo(() => filterBySFWindow(data?.rows || [], sfWindow, sfCustomStart, sfCustomEnd), [data, sfWindow, sfCustomStart, sfCustomEnd]);
  const fields = [
    { key: "implied_lease_pct", label: "Implied lease", color: FLOW_IN_COLOR, fmt: fmtPct },
    { key: "sofr_pct", label: "SOFR", color: STOCK_REG_COLOR, fmt: fmtPct },
    { key: "carry_annualized_pct", label: "Annualized carry (front → next)", color: FLOW_RELABEL_COLOR, fmt: fmtPct },
  ];
  if (error) return <div className="comex-error">Implied lease: {error}</div>;
  if (!data) return <div className="comex-loading">Loading…</div>;
  return (
    <div>
      {rows.length === 0 ? <Caption>No curve-spread days in this window.</Caption>
        : <SimpleLine rows={rows} lines={[{ key: "carry_annualized_pct", color: FLOW_RELABEL_COLOR, label: "Annualized carry (front → next)", eli5: "The curve-spread between the front and next delivery months, annualized.", fmt: fmtPct }, { key: "sofr_pct", color: STOCK_REG_COLOR, label: "SOFR", eli5: "Secured overnight financing rate, the latest print on or before each day (none if older than 7 days).", fmt: fmtPct }, { key: "implied_lease_pct", color: FLOW_IN_COLOR, label: "Implied lease", eli5: "SOFR minus annualized carry. A derived estimate, not an official LBMA lease rate; negative when carry exceeds SOFR.", fmt: fmtPct }]} fields={fields} pinnedDate={pinnedDate} yFmt={(v) => `${v.toFixed(1)}%`} />}
      <Caption><b>Formula:</b> {data.formula}. A derived estimate from AV's own front/next curve spread and SOFR — not an official LBMA lease rate, and a negative reading is simply what the formula returns when annualized carry exceeds SOFR. A day with a missing price or a SOFR print more than 7 days old has no reading.</Caption>
    </div>
  );
}

export default function StockContextPanel({ sfWindow, sfCustomStart, sfCustomEnd, pinnedDate }) {
  const [metal, setMetal] = useState("XAG");
  return (
    <div>
      <div style={{ marginBottom: 6, fontSize: 12, color: TEXT_MUTED }}>
        Metal for the LBMA and lease sections:{" "}
        <select value={metal} onChange={(e) => setMetal(e.target.value)}>
          <option value="XAG">Silver</option>
          <option value="XAU">Gold</option>
        </select>
      </div>
      <details className="collapsible-pane">
        <summary className="collapsible-pane-title"><ChartStaleness sourceKey="slv" /><span>SLV — ounces in trust (silver)</span></summary>
        <div className="collapsible-pane-body"><SlvSection sfWindow={sfWindow} sfCustomStart={sfCustomStart} sfCustomEnd={sfCustomEnd} pinnedDate={pinnedDate} /></div>
      </details>
      <details className="collapsible-pane">
        <summary className="collapsible-pane-title"><ChartStaleness sourceKey="lbma_vault" /><span>LBMA — London vault holdings (monthly)</span></summary>
        <div className="collapsible-pane-body"><LbmaSection metal={metal} pinnedDate={pinnedDate} /></div>
      </details>
      <details className="collapsible-pane">
        <summary className="collapsible-pane-title"><ChartStaleness sourceKey="futures_curve_spread" /><span>Implied lease rate (derived)</span></summary>
        <div className="collapsible-pane-body"><LeaseSection metal={metal} sfWindow={sfWindow} sfCustomStart={sfCustomStart} sfCustomEnd={sfCustomEnd} pinnedDate={pinnedDate} /></div>
      </details>
    </div>
  );
}
