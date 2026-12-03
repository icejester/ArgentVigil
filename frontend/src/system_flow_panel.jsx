import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ComposedChart, LineChart, Line, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine,
} from "recharts";
import { apiFetch } from "./api_client";
import { FORCE_REFRESH_EVENT } from "./refresh_controls";
import ChartStaleness from "./chart_staleness";
import { nearestRowDate, xTicks, filterBySFWindow } from "./date_utils";
import { TEXT_MUTED, TEXT_SUBTLE } from "./palette";
import {
  fmtOz, fmtSignedOz, Caption, RowTooltipContent,
  STOCK_REG_COLOR, STOCK_ELIG_COLOR, FLOW_IN_COLOR, FLOW_OUT_COLOR, FLOW_OUT_ELIG_COLOR, FLOW_RELABEL_COLOR,
} from "./stock_flow_shared";

// Stock & Flow Story #4 (system-level flow) and Story #8 (delivery-month
// pressure). Descriptive only: no score, no threshold colouring, no claim that
// a delivery notice caused any vault movement. Each series keeps its own dates.

const mTick = (v) => `${(v / 1e6).toFixed(1)}M`;

function SeriesChart({ title, data, height = 190, pinnedDate, onPin, fields, children, empty }) {
  const pinSnapped = nearestRowDate(data, pinnedDate);
  return (
    <div style={{ marginTop: 12 }}>
      <div style={{ fontSize: 12, color: TEXT_MUTED, marginBottom: 2 }}>{title}</div>
      {data.length === 0 ? <Caption>{empty || "No data in this window."}</Caption> : (
        <>
          <ResponsiveContainer width="100%" height={height}>
            <ComposedChart data={data} stackOffset="sign" onClick={(s) => s?.activeLabel && onPin?.(s.activeLabel)}>
              <CartesianGrid stroke="#232938" />
              <XAxis dataKey="date" ticks={xTicks(data, 8)} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
              <YAxis tickFormatter={mTick} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
              <ReferenceLine y={0} stroke="#5b657b" />
              {pinSnapped && <ReferenceLine x={pinSnapped} stroke="#e0a84c" strokeDasharray="3 3" />}
              <Tooltip content={<RowTooltipContent rows={data} fields={fields} />} />
              {children}
            </ComposedChart>
          </ResponsiveContainer>
          {pinSnapped && (
            <div style={{ marginTop: 4 }}>
              <RowTooltipContent active label={pinSnapped} rows={data} fields={fields} />
            </div>
          )}
        </>
      )}
    </div>
  );
}

function DeliveryMonthSection({ metal }) {
  const [months, setMonths] = useState(null);
  const [selected, setSelected] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    let alive = true;
    setMonths(null);
    apiFetch(`/api/vault-flow/db/delivery-month?metal=${metal}&months=4`)
      .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
      .then((j) => { if (alive) { setMonths(j.data); setSelected(j.data.months.length ? j.data.months[j.data.months.length - 1].month : null); } })
      .catch((e) => alive && setError(e.message));
    return () => { alive = false; };
  }, [metal]);

  if (error) return <div className="comex-error">Delivery-month: {error}</div>;
  if (!months) return <div className="comex-loading">Loading…</div>;
  if (!months.months.length) return <Caption>No delivery notices persisted yet.</Caption>;

  const m = months.months.find((x) => x.month === selected) || months.months[months.months.length - 1];
  const chartData = m.days.map((d) => ({ ...d, date: d.date }));
  const fields = [
    { key: "cumulative_stopped_oz", label: "Cumulative stopped (notices × contract size)", color: FLOW_RELABEL_COLOR },
    { key: "registered_oz", label: "Registered", color: STOCK_REG_COLOR },
    { key: "eligible_oz", label: "Eligible (headroom)", color: STOCK_ELIG_COLOR },
  ];
  const th = { textAlign: "right" };
  return (
    <div>
      <Caption>
        'Month' is the calendar month of the notice date — an approximation of the delivery month (a month's contract
        notices begin at the end of the prior month). Descriptive only; no stress score or threshold.
      </Caption>
      <div className="comex-table-wrap">
        <table className="comex-table comex-table--zebra">
          <thead>
            <tr>
              <th>Month</th><th style={th}>Notice days</th><th style={th}>Stopped to date</th>
              <th style={th}>Registered at month start</th><th style={th}>Registered latest</th>
              <th style={th}>Eligible latest</th><th style={th}>Elig → reg conversions</th>
            </tr>
          </thead>
          <tbody>
            {months.months.map((x) => (
              <tr key={x.month} onClick={() => setSelected(x.month)} style={{ cursor: "pointer", outline: x.month === m.month ? "1px solid #7b9fff" : "none" }}>
                <td>{x.month}</td>
                <td style={th}>{x.notice_days}</td>
                <td style={th}>{fmtOz(x.cumulative_stopped_oz)}</td>
                <td style={th}>{fmtOz(x.registered_at_month_start_oz)}</td>
                <td style={th}>{fmtOz(x.registered_latest_oz)}</td>
                <td style={th}>{fmtOz(x.eligible_latest_oz)}</td>
                <td style={th} title={x.conversions_coverage_complete ? "" : `Vault line items only start ${months.vault_flow_coverage_start ?? "—"}; earlier conversions are unknown, not zero.`}>
                  {x.elig_to_reg_conversions_oz == null ? "—" : fmtOz(x.elig_to_reg_conversions_oz)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div style={{ fontSize: 12, color: TEXT_MUTED, marginTop: 10 }}>{m.month} — daily, one axis (ounces)</div>
      <ResponsiveContainer width="100%" height={220}>
        <LineChart data={chartData}>
          <CartesianGrid stroke="#232938" />
          <XAxis dataKey="date" tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
          <YAxis tickFormatter={(v) => `${(v / 1e6).toFixed(0)}M`} tick={{ fill: TEXT_MUTED, fontSize: 11 }} />
          <Tooltip content={<RowTooltipContent rows={chartData} fields={fields} />} />
          <Line dataKey="cumulative_stopped_oz" stroke={FLOW_RELABEL_COLOR} dot={false} strokeWidth={2} isAnimationActive={false} />
          <Line dataKey="registered_oz" stroke={STOCK_REG_COLOR} dot={false} strokeWidth={2} isAnimationActive={false} />
          <Line dataKey="eligible_oz" stroke={STOCK_ELIG_COLOR} dot={false} strokeWidth={2} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
      <div className="comex-legend-list comex-legend-list--horizontal">
        {fields.map((f) => (
          <span key={f.key} className="comex-legend-item"><span className="comex-legend-swatch" style={{ background: f.color }} />{f.label}</span>
        ))}
      </div>
      <Caption>
        Each series carries its own as-of date: notices from the delivery-notice report, inventory from the COMEX aggregate.
        Click a month above to chart it; the other months are the baseline for "is this month unusual."
      </Caption>
    </div>
  );
}

export default function SystemFlowPanel({ metal, sfWindow, sfCustomStart, sfCustomEnd, pinnedDate, onPin }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    try {
      const r = await apiFetch(`/api/vault-flow/db/system?metal=${metal}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setData((await r.json()).data);
      setError(null);
    } catch (e) { setError(e.message); }
  }, [metal]);

  useEffect(() => {
    setData(null);
    load();
    window.addEventListener(FORCE_REFRESH_EVENT, load);
    return () => window.removeEventListener(FORCE_REFRESH_EVENT, load);
  }, [load]);

  const flow = useMemo(() => filterBySFWindow(
    (data?.vault_flow || []).map((d) => ({
      ...d, date: d.report_date,
      neg_withdrawn_reg: -d.withdrawn_reg_oz, neg_withdrawn_elig: -d.withdrawn_elig_oz,
      neg_reg_to_elig: -d.reg_to_elig_oz,
    })), sfWindow, sfCustomStart, sfCustomEnd), [data, sfWindow, sfCustomStart, sfCustomEnd]);
  const notices = useMemo(() => filterBySFWindow(
    (data?.delivery_stopped || []).map((n) => ({ ...n, date: n.date })), sfWindow, sfCustomStart, sfCustomEnd),
    [data, sfWindow, sfCustomStart, sfCustomEnd]);

  const netFields = [
    { key: "received_oz", label: "Received", color: FLOW_IN_COLOR },
    { key: "withdrawn_reg_oz", label: "Withdrawn (registered side)", color: FLOW_OUT_COLOR },
    { key: "withdrawn_elig_oz", label: "Withdrawn (eligible side)", color: FLOW_OUT_ELIG_COLOR },
    { key: "net_physical_oz", label: "Net physical (received − withdrawn)", color: TEXT_MUTED, fmt: fmtSignedOz },
    { key: "net_physical_5d_oz", label: "5-report rolling net", color: TEXT_MUTED, fmt: fmtSignedOz },
    { key: "net_physical_20d_oz", label: "20-report rolling net", color: TEXT_MUTED, fmt: fmtSignedOz },
  ];
  const relabelFields = [
    { key: "reg_to_elig_oz", label: "Registered → eligible (warrants cancelled)", color: FLOW_RELABEL_COLOR },
    { key: "elig_to_reg_oz", label: "Eligible → registered (metal warranted)", color: STOCK_REG_COLOR },
  ];
  const noticeFields = [
    { key: "stopped_oz", label: "Stopped (contracts × contract size)", color: FLOW_RELABEL_COLOR },
    { key: "stopped_contracts", label: "Stopped (contracts)", color: TEXT_MUTED, fmt: (v) => (v == null ? "—" : v) },
  ];

  if (error) return <div className="comex-error">System flow: {error}</div>;
  if (!data) return <div className="comex-loading">Loading system flow…</div>;

  return (
    <div>
      <details className="collapsible-pane" open>
        <summary className="collapsible-pane-title">
          <ChartStaleness sourceKey={metal === "XAU" ? ["comex_gold_depositories", "gold_delivery_notices"] : ["comex_silver_depositories", "delivery_notices"]} />
          <span>System flow &amp; the delivery sequence</span>
        </summary>
        <div className="collapsible-pane-body">
          <Caption>
            Three separate series, each on its own dates. They tend to run notice → cancellation → withdrawal, but delivery
            notices are by clearing firm, not vault: nothing here says any notice caused any withdrawal.
            {data.coverage_start && <> Vault line items start {data.coverage_start}.</>}
          </Caption>
          <SeriesChart title="Physical flow — metal that actually entered / left COMEX vaults (rolling lines appear once enough reports exist)"
            data={flow} pinnedDate={pinnedDate} onPin={onPin} fields={netFields}
            empty="No vault line items in this window yet.">
            <Bar dataKey="received_oz" stackId="p" fill={FLOW_IN_COLOR} isAnimationActive={false} />
            <Bar dataKey="neg_withdrawn_reg" stackId="p" fill={FLOW_OUT_COLOR} isAnimationActive={false} />
            <Bar dataKey="neg_withdrawn_elig" stackId="p" fill={FLOW_OUT_ELIG_COLOR} isAnimationActive={false} />
            <Line dataKey="net_physical_5d_oz" stroke="#c8d0de" dot={false} connectNulls={false} isAnimationActive={false} />
            <Line dataKey="net_physical_20d_oz" stroke="#94a3b8" strokeDasharray="4 3" dot={false} connectNulls={false} isAnimationActive={false} />
          </SeriesChart>
          <SeriesChart title="Relabels — status changes, no metal moves (outlined)"
            data={flow} pinnedDate={pinnedDate} onPin={onPin} fields={relabelFields} height={150}>
            <Bar dataKey="neg_reg_to_elig" fill={FLOW_RELABEL_COLOR} fillOpacity={0.15} stroke={FLOW_RELABEL_COLOR} isAnimationActive={false} />
            <Bar dataKey="elig_to_reg_oz" fill={STOCK_REG_COLOR} fillOpacity={0.15} stroke={STOCK_REG_COLOR} isAnimationActive={false} />
          </SeriesChart>
          <SeriesChart title="Delivery notices stopped (own dates; ounces = contracts × contract size)"
            data={notices} pinnedDate={pinnedDate} onPin={onPin} fields={noticeFields} height={150}>
            <Bar dataKey="stopped_oz" fill={FLOW_RELABEL_COLOR} isAnimationActive={false} />
          </SeriesChart>
        </div>
      </details>

      <details className="collapsible-pane">
        <summary className="collapsible-pane-title">
          <ChartStaleness sourceKey={metal === "XAU" ? ["gold_delivery_notices", "comex_gold_history"] : ["delivery_notices", "comex_silver_history"]} />
          <span>Delivery-month pressure</span>
        </summary>
        <div className="collapsible-pane-body">
          <DeliveryMonthSection metal={metal} />
        </div>
      </details>
    </div>
  );
}
