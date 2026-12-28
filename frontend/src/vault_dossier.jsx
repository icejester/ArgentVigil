import { useEffect, useMemo, useState } from "react";
import {
  Area, ComposedChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine, Legend,
} from "recharts";
import { apiFetch } from "./api_client";
import { xTicks, filterBySFWindow, nearestRowDate } from "./date_utils";
import { TEXT_MUTED, TEXT_SUBTLE } from "./palette";
import {
  fmtOz, fmtSignedOz, fmtPct, vaultLabel, isEnhancedVariant, Eli5, Caption, RangeSelector, RowTooltipContent, HATCH_BG, ClickLegend, seriesOpacity,
  STOCK_REG_COLOR, STOCK_ELIG_COLOR, FLOW_IN_COLOR, FLOW_OUT_COLOR, FLOW_RELABEL_COLOR,
} from "./stock_flow_shared";

// Stock & Flow Story #3: the vault dossier — a dedicated screen for one
// depository company (same drill-in idea as Money Management's bank screen).
// CME reports inventory per depository COMPANY, never per facility; the page
// says so wherever it matters.

const CONFIDENCE = {
  documented: { color: FLOW_IN_COLOR, text: "documented" },
  reported: { color: FLOW_RELABEL_COLOR, text: "reported" },
  unverified: { color: FLOW_OUT_COLOR, text: "UNVERIFIED — lore, not fact" },
};

function osmEmbedUrl(lat, lon) {
  const dx = 0.03, dy = 0.018;
  return `https://www.openstreetmap.org/export/embed.html?bbox=${lon - dx},${lat - dy},${lon + dx},${lat + dy}&layer=mapnik&marker=${lat},${lon}`;
}
const osmLink = (lat, lon) => `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=13/${lat}/${lon}`;

function Section({ title, children }) {
  return (
    <div style={{ marginTop: 18 }}>
      <div style={{ fontWeight: 600, color: "#c8d0de", marginBottom: 6 }}>{title}</div>
      {children}
    </div>
  );
}

function SourceList({ sources }) {
  if (!sources?.length) return null;
  return (
    <div style={{ fontSize: 11, color: TEXT_SUBTLE }}>
      Sources:{" "}
      {sources.map((s, i) => (
        <span key={i}>
          {i > 0 && " · "}
          {/^https?:/.test(s) ? <a href={s} target="_blank" rel="noreferrer noopener" style={{ color: TEXT_MUTED }}>{s.replace(/^https?:\/\/(www\.)?/, "").slice(0, 60)}</a> : s}
        </span>
      ))}
    </div>
  );
}

function LogTable({ rows, multiVariant, pinnedDate }) {
  const [key, setKey] = useState("report_date");
  const [dir, setDir] = useState(-1);
  const cols = [
    ["report_date", "Report"], ["activity_date", "Activity"],
    ...(multiVariant ? [["depository", "Account"]] : []),
    ["total_received", "Received"], ["total_withdrawn", "Withdrawn"],
    ["reg_adjustment", "Reg adj."], ["elig_adjustment", "Elig adj."], ["movement", "Type"],
  ];
  const sorted = useMemo(() => {
    const out = [...rows];
    out.sort((a, b) => {
      const x = a[key], y = b[key];
      if (x == null && y == null) return 0;
      if (x == null) return 1;           // NULLs always last
      if (y == null) return -1;
      return (x < y ? -1 : x > y ? 1 : 0) * dir;
    });
    return out;
  }, [rows, key, dir]);
  const click = (k) => { if (k === key) setDir(-dir); else { setKey(k); setDir(-1); } };
  return (
    <div className="comex-table-wrap comex-table-wrap--capped">
      <table className="comex-table comex-table--zebra">
        <thead>
          <tr>{cols.map(([k, label]) => (
            <th key={k} onClick={() => click(k)} style={{ cursor: "pointer" }}>{label}{key === k ? (dir < 0 ? " ▼" : " ▲") : ""}</th>
          ))}</tr>
        </thead>
        <tbody>
          {sorted.map((r) => (
            <tr key={`${r.report_date}|${r.depository}`} style={r.report_date === pinnedDate ? { outline: "1px solid #e0a84c" } : undefined}>
              <td>{r.report_date}</td>
              <td>{r.activity_date ?? "—"}</td>
              {multiVariant && <td>{isEnhancedVariant(r.depository) ? "Enhanced delivery" : "Standard"}</td>}
              <td>{fmtOz(r.total_received)}</td>
              <td>{fmtOz(r.total_withdrawn)}</td>
              <td>{fmtSignedOz(r.reg_adjustment)}</td>
              <td>{fmtSignedOz(r.elig_adjustment)}</td>
              <td>
                {r.movement === "mixed" && r.derived ? "ambiguous" : (r.movement ?? "—")}
                {r.derived && <span style={{ color: TEXT_SUBTLE }} title="Derived from day-over-day balances (received/withdrawn/adjustment weren't stored yet)"> · derived</span>}
                {r.reconciles === false && <span style={{ color: FLOW_RELABEL_COLOR }} title="Line items don't reconcile"> ⚠ unreconciled</span>}
                {r.reconciles == null && r.movement != null && <span style={{ color: TEXT_SUBTLE }} title="Some line items missing"> (partial)</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function VaultDossier({
  metal, depository, onBack,
  // Shared Stock & Flow range + global pin: the dossier follows whatever the
  // tab header (or this page's own selector, bound to the same state) is set to.
  sfWindow, setSfWindow, sfCustomStart, sfCustomEnd, setSfCustomStart, setSfCustomEnd, pinnedDate, onPin,
}) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    let alive = true;
    setData(null);
    setError(null);
    apiFetch(`/api/depositories/db/dossier?metal=${metal}&depository=${encodeURIComponent(depository)}`)
      .then(async (r) => {
        if (r.status === 404) throw new Error("This depository isn't in the reference table yet.");
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((j) => alive && setData(j.data))
      .catch((e) => alive && setError(e.message));
    return () => { alive = false; };
  }, [metal, depository]);

  // Stock history: one row per date, variants (standard + enhanced delivery) summed.
  const stock = useMemo(() => {
    const byDate = {};
    for (const r of data?.stock_history || []) {
      const d = (byDate[r.date] ||= { date: r.date, registered: 0, eligible: 0, total: 0 });
      d.registered += r.registered || 0;
      d.eligible += r.eligible || 0;
      d.total = d.registered + d.eligible;
    }
    return filterBySFWindow(Object.values(byDate).sort((a, b) => a.date.localeCompare(b.date)), sfWindow, sfCustomStart, sfCustomEnd);
  }, [data, sfWindow, sfCustomStart, sfCustomEnd]);

  // Flow history per report date, summed across variants. Withdrawals plot
  // downward; relabel is its own outlined series (signed: below zero = registered → eligible).
  const [grain, setGrain] = useState("auto");
  const [clicked, setClicked] = useState(null);
  const flowDaily = useMemo(() => {
    const byDate = {};
    for (const r of data?.flow_history || []) {
      const d = (byDate[r.report_date] ||= { date: r.report_date, received: 0, withdrawn: 0, relabel: 0 });
      if (r.total_received != null) d.received += r.total_received;
      if (r.total_withdrawn != null) d.withdrawn -= r.total_withdrawn;
      if (r.reg_adjustment != null) d.relabel += r.reg_adjustment;
    }
    return filterBySFWindow(Object.values(byDate).sort((a, b) => a.date.localeCompare(b.date)), sfWindow, sfCustomStart, sfCustomEnd);
  }, [data, sfWindow, sfCustomStart, sfCustomEnd]);
  const weekly = grain === "week" || (grain === "auto" && flowDaily.length > 60);
  const flow = useMemo(() => {
    let rows = flowDaily;
    if (weekly) {
      const byWeek = {};
      for (const r of flowDaily) {
        const dt = new Date(r.date + "T00:00:00Z");
        dt.setUTCDate(dt.getUTCDate() - ((dt.getUTCDay() + 6) % 7));
        const k = dt.toISOString().slice(0, 10);
        const w = (byWeek[k] ||= { date: k, received: 0, withdrawn: 0, relabel: 0 });
        w.received += r.received; w.withdrawn += r.withdrawn; w.relabel += r.relabel;
      }
      rows = Object.values(byWeek).sort((a, b) => a.date.localeCompare(b.date));
    }
    let cum = 0;
    return rows.map((r) => { cum += r.received + r.withdrawn; return { ...r, net: r.received + r.withdrawn, cumulative: cum }; });
  }, [flowDaily, weekly]);

  const combined = useMemo(() => {
    const m = {};
    for (const r of stock) m[r.date] = { ...r };
    for (const r of flow) m[r.date] = { ...(m[r.date] || { date: r.date }), received: r.received, withdrawn: r.withdrawn, relabel: r.relabel };
    const rows = Object.values(m).sort((a, b) => a.date.localeCompare(b.date));
    // Stacked areas treat a missing value as 0 (giant downward spikes on flow-only
    // dates). Bridge only INTERIOR gaps with the last real reading (as-of) and
    // drop rows outside the stock series' own coverage; never extend past it.
    const first = stock.length ? stock[0].date : null;
    const last = stock.length ? stock[stock.length - 1].date : null;
    let prev = null;
    const out = [];
    for (const r of rows) {
      if (first == null || r.date < first || r.date > last) continue;
      if (r.registered != null) prev = r;
      else if (prev) { r.registered = prev.registered; r.eligible = prev.eligible; r.total = prev.total; }
      out.push(r);
    }
    return out;
  }, [stock, flow]);

  // Axis scaling: stock axis hugs the data with headroom below so the flow bars
  // get their own band; flow axis is symmetric about zero (equal-size in/out)
  // and sized so bars occupy the lower ~third rather than fighting the stock.
  const scale = useMemo(() => {
    let lo = Infinity, hi = -Infinity, m = 0;
    for (const r of combined) {
      if (r.registered != null) lo = Math.min(lo, r.registered);
      if (r.total != null) hi = Math.max(hi, r.total);
      for (const v of [r.received, r.withdrawn, r.relabel]) if (v != null) m = Math.max(m, Math.abs(v));
    }
    if (!isFinite(lo) || !isFinite(hi)) return { stock: ["auto", "auto"], flow: ["auto", "auto"], flowTicks: undefined, dec: 1 };
    const span = Math.max(hi - lo, hi * 0.02, 1);
    const fm = (m || 1) * 1.1;
    return {
      stock: [Math.max(0, lo - span * 0.9), hi + span * 0.08],
      flow: [-fm, fm * 3.2],
      flowTicks: [-fm, 0, fm],
      dec: span < 2e6 ? 2 : 1,
    };
  }, [combined]);

  if (error) return <div><button className="comex-range-btn" onClick={onBack}>← Back</button><div className="comex-error">{error}</div></div>;
  if (!data) return <div className="comex-loading">Loading dossier…</div>;

  const { depository: dep, facilities, today, events } = data;
  const multiVariant = (today?.variants?.length || 0) > 1;
  const latestFlowDate = data.flow_history.length ? data.flow_history[data.flow_history.length - 1].report_date : null;
  const todaysFlow = data.flow_history.filter((r) => r.report_date === latestFlowDate);
  const todayPhysical = todaysFlow.reduce((s, r) => s + ((r.physical_net_oz) ?? 0), 0);
  const todayRelabel = todaysFlow.reduce((s, r) => s + (r.reg_adjustment ?? 0), 0);

  const chartPin = nearestRowDate(combined, pinnedDate);
  const legendItems = [
    { key: "registered", label: "Registered (left axis, stacked)", color: STOCK_REG_COLOR, eli5: "Warranted metal — deliverable against a COMEX contract. Drawn as the lower band of the stack." },
    { key: "eligible", label: "Eligible (stacked on top; upper edge = vault total)", color: STOCK_ELIG_COLOR, eli5: "Stored in this vault but not warranted. Stacked on registered, so the top edge of the two bands is the vault's total." },
    { key: "received", label: "Received (right axis)", color: FLOW_IN_COLOR, eli5: "Ounces that physically arrived at the vault. One of only two things that move metal." },
    { key: "withdrawn", label: "Withdrawn", color: FLOW_OUT_COLOR, fmt: (v) => fmtOz(v == null ? null : Math.abs(v)), eli5: "Ounces that physically left the vault. Drawn downward on the flow axis." },
    { key: "relabel", label: "Relabel — outlined, no metal moves", color: FLOW_RELABEL_COLOR, hatch: true, fmt: fmtSignedOz, eli5: "A status change between registered and eligible (a warrant cancelled or metal warranted). No metal moves; negative = registered → eligible." },
  ];
  const chartFields = [
    { key: "total", label: "Total", color: "#e6e9f0" },
    { key: "registered", label: "Registered", color: STOCK_REG_COLOR },
    { key: "eligible", label: "Eligible", color: STOCK_ELIG_COLOR },
    { key: "received", label: "Received", color: FLOW_IN_COLOR },
    { key: "withdrawn", label: "Withdrawn", color: FLOW_OUT_COLOR, fmt: (v) => fmtOz(v == null ? null : Math.abs(v)) },
    { key: "relabel", label: "Relabel (negative = registered → eligible)", color: FLOW_RELABEL_COLOR, fmt: fmtSignedOz },
  ];

  return (
    <div>
      <div style={{ display: "flex", gap: 10, alignItems: "center", marginBottom: 8 }}>
        <button className="comex-range-btn" onClick={onBack}>← Back to vaults</button>
        <span style={{ color: TEXT_SUBTLE, fontSize: 12 }}>COMEX — {metal === "XAU" ? "Gold" : "Silver"} › {dep.display_name}</span>
      </div>

      <div style={{ display: "flex", gap: 24, flexWrap: "wrap", alignItems: "flex-start" }}>
        <div style={{ flex: "1 1 380px", minWidth: 0 }}>
      {/* 1. Identity */}
      <div style={{ fontSize: 20, fontWeight: 700, color: "#c8d0de" }}>{dep.display_name}</div>
      <div style={{ color: TEXT_MUTED, fontSize: 13, marginTop: 4 }}>
        <div>Listed by CME as: <code>{dep.depository_name}</code></div>
        <div>Operator: {dep.operator ?? "—"}</div>
        <div>
          Parent: {dep.parent_company ?? "not captured"}
          {dep.parent_company && dep.parent_confidence && <span style={{ color: TEXT_SUBTLE }}> ({dep.parent_confidence})</span>}
        </div>
        <div>Approved for: {dep.metals_approved ? dep.metals_approved.join(", ") : "not captured"}</div>
        {dep.approval_notes && <div style={{ color: TEXT_SUBTLE }}>{dep.approval_notes}</div>}
      </div>

      {/* 4. Today */}
      <Section title="Today">
        {!today ? <Caption>No inventory persisted for this depository in {metal === "XAU" ? "gold" : "silver"}.</Caption> : (
          <div>
            <div style={{ color: TEXT_MUTED, fontSize: 13 }}>
              {today.date} · {fmtOz(today.total)} total · {fmtPct((today.share_of_comex_total ?? null) == null ? null : today.share_of_comex_total * 100, 1)} of COMEX · rank {today.rank} of {today.of}
            </div>
            <div style={{ display: "flex", height: 16, background: "#1a1f2b", marginTop: 6, maxWidth: 520 }}>
              <div style={{ width: `${today.total ? (today.registered / today.total) * 100 : 0}%`, background: STOCK_REG_COLOR }} />
              <div style={{ width: `${today.total ? (today.eligible / today.total) * 100 : 0}%`, background: STOCK_ELIG_COLOR }} />
            </div>
            <div style={{ fontSize: 12, color: TEXT_SUBTLE }}>Registered {fmtOz(today.registered)} · Eligible {fmtOz(today.eligible)}</div>
            {multiVariant && today.variants.map((v) => (
              <div key={v.depository} style={{ fontSize: 11, color: TEXT_SUBTLE }}>
                {isEnhancedVariant(v.depository) ? "Enhanced delivery" : "Standard"}: {fmtOz(v.total)} (reg {fmtOz(v.registered)}, elig {fmtOz(v.eligible)})
              </div>
            ))}
            {latestFlowDate && (
              <div style={{ fontSize: 12, marginTop: 6 }}>
                Movement in report {latestFlowDate}:{" "}
                <span style={{ color: todayPhysical >= 0 ? FLOW_IN_COLOR : FLOW_OUT_COLOR }}>{fmtSignedOz(todayPhysical)} physical</span>
                {" · "}
                <span style={{ color: FLOW_RELABEL_COLOR }}>{todayRelabel === 0 ? "no relabel" : `⇄ ${fmtOz(Math.abs(todayRelabel))} ${todayRelabel < 0 ? "registered → eligible" : "eligible → registered"}`}</span>
              </div>
            )}
          </div>
        )}
      </Section>

        </div>
        <div style={{ flex: "1 1 380px", minWidth: 0 }}>
      {/* 2. Location + 3. Imagery */}
      <Section title="Location">
        <Caption>{data.inventory_scope_note}</Caption>
        {facilities.length === 0 && <Caption>No facility location captured for this depository.</Caption>}
        <div style={{ display: "flex", gap: 14, flexWrap: "wrap" }}>
          {facilities.map((f) => (
            <div key={f.id} style={{ width: 340, maxWidth: "100%" }}>
              {f.lat != null && f.lon != null && (
                <iframe title={`Map: ${f.city}`} src={osmEmbedUrl(f.lat, f.lon)} loading="lazy"
                  style={{ width: "100%", height: 200, border: "1px solid #2e3547" }} />
              )}
              <div style={{ fontSize: 12, color: TEXT_MUTED, marginTop: 4 }}>
                {[f.address, f.city, f.state].filter(Boolean).join(", ")}
              </div>
              <div style={{ fontSize: 11, color: TEXT_SUBTLE }}>
                {f.coord_precision === "city" && "Pin is a city-level centroid, not the street address. "}
                Address source: {f.address_source} ({f.address_confidence}).
                {f.note && <> {f.note}</>}
                {f.lat != null && <> <a href={osmLink(f.lat, f.lon)} target="_blank" rel="noreferrer noopener" style={{ color: TEXT_MUTED }}>Open map ↗</a></>}
              </div>
              {f.image_url && (
                <div style={{ marginTop: 6 }}>
                  <img src={f.image_url} alt={`${dep.display_name}, ${f.city}`} style={{ maxWidth: "100%" }} />
                  <div style={{ fontSize: 10, color: TEXT_SUBTLE }}>{f.image_attribution} · {f.image_license}</div>
                </div>
              )}
            </div>
          ))}
        </div>
        <div style={{ fontSize: 10, color: TEXT_SUBTLE, marginTop: 4 }}>Map © OpenStreetMap contributors.</div>
      </Section>

        </div>
      </div>

      <div style={{ marginTop: 18 }}>
        <RangeSelector value={sfWindow} onChange={setSfWindow} customStart={sfCustomStart} customEnd={sfCustomEnd}
          onCustomStart={setSfCustomStart} onCustomEnd={setSfCustomEnd} />
        <Caption>Range and pinned date are shared with the rest of Stock &amp; Flow: change them here or in the tab header. Click a chart to pin a date.</Caption>
      </div>

      {/* 5+6. Combined stock + flow chart */}
      <Section title="Stock and flow">
        <div className="comex-range-selector" style={{ marginBottom: 6 }}>
          {[["auto", "Auto"], ["day", "Daily"], ["week", "Weekly"]].map(([k, l]) => (
            <button key={k} className={`comex-range-btn${grain === k ? " active" : ""}`} onClick={() => setGrain(k)}>{l}</button>
          ))}
          <span style={{ color: TEXT_SUBTLE, fontSize: 12, marginLeft: 8 }}>{weekly ? "bars = weeks (Mon start)" : "bars = report days"}</span>
        </div>
        {combined.length < 2 ? <Caption>Not enough persisted days in this window.</Caption> : (
          <ResponsiveContainer width="100%" height={420}>
            <ComposedChart data={combined} stackOffset="sign" barCategoryGap="12%" onClick={(st) => st?.activeLabel && onPin?.(st.activeLabel)}>
              <CartesianGrid stroke="#232938" />
              <XAxis dataKey="date" ticks={xTicks(combined, 10)} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
              <YAxis yAxisId="stock" domain={scale.stock} allowDataOverflow tickFormatter={(v) => `${(v / 1e6).toFixed(scale.dec)}M`} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
              <YAxis yAxisId="flow" orientation="right" domain={scale.flow} allowDataOverflow ticks={scale.flowTicks} tickFormatter={(v) => `${(v / 1e6).toFixed(scale.dec)}M`} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
              <YAxis yAxisId="relabel" hide domain={scale.flow} allowDataOverflow />
              <ReferenceLine yAxisId="flow" y={0} stroke="#5b657b" />
              {chartPin && <ReferenceLine yAxisId="stock" x={chartPin} stroke="#e0a84c" strokeDasharray="3 3" />}
              <Tooltip content={<RowTooltipContent rows={combined} fields={chartFields} />} />
              <Area yAxisId="stock" type="monotone" dataKey="registered" stackId="s" stroke={STOCK_REG_COLOR} strokeWidth={clicked === "registered" ? 4 : 2.5} strokeOpacity={seriesOpacity(clicked, "registered")} fill={STOCK_REG_COLOR} fillOpacity={seriesOpacity(clicked, "registered", 0.35)} connectNulls isAnimationActive={false} />
              <Area yAxisId="stock" type="monotone" dataKey="eligible" stackId="s" stroke={STOCK_ELIG_COLOR} strokeWidth={clicked === "eligible" ? 4 : 2.5} strokeOpacity={seriesOpacity(clicked, "eligible")} fill={STOCK_ELIG_COLOR} fillOpacity={seriesOpacity(clicked, "eligible", 0.25)} connectNulls isAnimationActive={false} />
              <Bar yAxisId="flow" dataKey="received" stackId="phys" fill={FLOW_IN_COLOR} fillOpacity={seriesOpacity(clicked, "received")} isAnimationActive={false} />
              <Bar yAxisId="flow" dataKey="withdrawn" stackId="phys" fill={FLOW_OUT_COLOR} fillOpacity={seriesOpacity(clicked, "withdrawn")} isAnimationActive={false} />
              <Bar yAxisId="relabel" dataKey="relabel" fill={FLOW_RELABEL_COLOR} fillOpacity={seriesOpacity(clicked, "relabel", 0.15)} strokeOpacity={seriesOpacity(clicked, "relabel")} stroke={FLOW_RELABEL_COLOR} isAnimationActive={false} />
            </ComposedChart>
          </ResponsiveContainer>
        )}
        {chartPin && <div style={{ marginTop: 4 }}><RowTooltipContent active label={chartPin} rows={combined} fields={chartFields} /></div>}
        <ClickLegend items={legendItems} clicked={clicked} onClick={setClicked} rows={combined} pinnedDate={pinnedDate} />
        <Caption>
          Stock in ounces on the left axis (zoomed to the data); flow on its own right axis. Days before {data.flow_history.find((r) => !r.derived)?.report_date ?? "line items began"} are <b>derived</b> from the
          vault's day-over-day balances: the change in total is exact physical movement; a day where total was flat and
          registered moved is a relabel; a day where both moved is ambiguous (physical exact, relabel unknown and
          not charted). Dates on older rows are the day AV stored them, so a day can be off by one.
        </Caption>
      </Section>

      <div style={{ display: "flex", gap: 24, flexWrap: "wrap", alignItems: "flex-start" }}>
        <div style={{ flex: "3 1 560px", minWidth: 0 }}>
      {/* 7. Movement log */}
      <Section title="Movement log">
        {data.flow_history.length === 0 ? <Caption>No line items yet.</Caption> : <LogTable rows={data.flow_history} multiVariant={multiVariant} pinnedDate={pinnedDate} />}
      </Section>

        </div>
        <div style={{ flex: "2 1 360px", minWidth: 0 }}>
      {/* 8. History / event log */}
      <Section title="History">
        {events.length === 0 && <Caption>No hand-maintained history for this vault yet.</Caption>}
        {events.map((e) => {
          const c = CONFIDENCE[e.confidence] || CONFIDENCE.unverified;
          return (
            <div key={e.id} style={{ borderLeft: `3px ${e.confidence === "unverified" ? "dashed" : "solid"} ${c.color}`, padding: "4px 0 6px 10px", marginBottom: 8 }}>
              <div style={{ fontSize: 13, color: "#c8d0de" }}>
                <span style={{ color: TEXT_SUBTLE }}>{e.event_date ?? "date unknown"} </span>{e.title}
              </div>
              <div style={{ fontSize: 11, color: c.color }}>{c.text}</div>
              {e.summary && <div style={{ fontSize: 12, color: TEXT_MUTED }}>{e.summary}</div>}
              <SourceList sources={e.sources} />
            </div>
          );
        })}
        <Caption>Hand-maintained from public sources and reviewed {data.reference_reviewed_as_of}. Confidence tags are part of the record: unverified entries are lore, not fact.</Caption>
      </Section>
        </div>
      </div>
    </div>
  );
}
