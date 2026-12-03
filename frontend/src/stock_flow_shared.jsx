// Shared helpers for the Stock & Flow panels (specs/stock-and-flow-spec.md):
// vault naming, number formats, the one generic row tooltip, and the legend
// copy. Kept in one place so the vault list, the dossier and the system-flow
// charts describe movement types identically.
import {
  STOCK_REG_COLOR, STOCK_ELIG_COLOR, FLOW_IN_COLOR, FLOW_OUT_COLOR, FLOW_OUT_ELIG_COLOR, FLOW_RELABEL_COLOR,
  TEXT_MUTED, TEXT_SUBTLE,
} from "./palette";

const VARIANT_RE = /\s*-\s*ENHANCED DELIVERY.*$/i;

// 'BRINK'S, INC.- ENHANCED DELIVERY (400 OZ ...)' -> "BRINK'S, INC." (mirrors backend/depositories.base_name)
export function baseVaultName(name) {
  return (name || "").replace(VARIANT_RE, "").trim();
}
export function isEnhancedVariant(name) {
  return VARIANT_RE.test(name || "");
}
// Readable names for the depositories seen in COMEX data (matches the
// display_name column of seed_data/comex_depositories.json); an unknown or
// newly approved depository falls back to the name exactly as CME prints it.
const VAULT_DISPLAY = {
  "ASAHI DEPOSITORY LLC": "Asahi Depository",
  "BRINK'S, INC.": "Brink's",
  "CNT DEPOSITORY, INC.": "CNT Depository",
  "DELAWARE DEPOSITORY": "Delaware Depository",
  "HSBC BANK, USA": "HSBC Bank USA",
  "INTERNATIONAL DEPOSITORY SERVICES OF DELAWARE": "Intl Depository Services (DE)",
  "JP MORGAN CHASE BANK NA": "JPMorgan Chase",
  "LOOMIS INTERNATIONAL (US) LLC": "Loomis International",
  "MALCA-AMIT USA, LLC": "Malca-Amit USA",
  "MANFRA, TORDELLA & BROOKES, LLC": "MTB (Manfra, Tordella & Brookes)",
  "STONEX PRECIOUS METALS LLC": "StoneX Precious Metals",
  "TEXAS PRECIOUS METALS, LLC": "Texas Precious Metals",
};
export function vaultLabel(name) {
  const base = baseVaultName(name);
  const label = VAULT_DISPLAY[base] || base;
  return isEnhancedVariant(name) ? `${label} (enhanced delivery)` : label;
}

export function fmtOz(v) {
  if (v == null) return "—";
  const a = Math.abs(v);
  if (a >= 1e6) return `${(v / 1e6).toFixed(2)}M oz`;
  if (a >= 1e3) return `${(v / 1e3).toFixed(1)}K oz`;
  return `${Math.round(v)} oz`;
}
export function fmtSignedOz(v) {
  if (v == null) return "—";
  if (v === 0) return "0 oz";
  return `${v > 0 ? "+" : "−"}${fmtOz(Math.abs(v))}`;
}
export function fmtPct(v, d = 2) {
  return v == null ? "—" : `${v.toFixed(d)}%`;
}

// Legend/explanations for movement types (UI_STANDARDS: click a row to reveal
// its detail and highlight it on the chart). Descriptive only — no view on
// what a movement implies about anyone's intent.
export const MOVEMENT_LEGEND = [
  { key: "registered", legendLabel: "Registered", color: STOCK_REG_COLOR,
    eli5: "Registered metal carries a warrant, which makes it deliverable against a COMEX contract. Registered is elastic: eligible metal can be warranted when the market pays for it, and warrants can be cancelled back to eligible." },
  { key: "eligible", legendLabel: "Eligible", color: STOCK_ELIG_COLOR,
    eli5: "Eligible metal is stored in an approved vault but has no warrant, so it is not deliverable as it stands. It is real metal in the building — a change in eligible is a plain physical fact, not a lesser one." },
  { key: "physical", legendLabel: "Physical in / out", color: FLOW_OUT_COLOR,
    eli5: "Received and withdrawn: ounces that actually entered or left the vault. This is the only column that moves metal. It is exact from the vault's own totals and is unaffected by relabeling. Green = received, red = withdrawn." },
  { key: "relabel", legendLabel: "Relabel (registered ⇄ eligible)", color: FLOW_RELABEL_COLOR,
    eli5: "An adjustment changes a vault's status labels without moving metal: a warrant cancelled (registered → eligible) or metal warranted (eligible → registered). Drawn outlined and hatched so it never reads as metal leaving or arriving. Neither direction implies anything about intent." },
];

// One tooltip-content function for both triggers (hover and the pinned box),
// per UI_STANDARDS. `fields` = [{ key, label, color, fmt }].
export function RowTooltipContent({ active, label, rows, fields, extra }) {
  if (!active || !label) return null;
  const row = rows.find((r) => r.date === label);
  if (!row) return null;
  return (
    <div style={{ background: "#1a1f2b", border: "1px solid #2e3547", padding: "8px 10px", fontSize: 12 }}>
      <div style={{ color: "#c8d0de", fontWeight: 600, marginBottom: 4 }}>{label}</div>
      {fields.map((f) => (
        <div key={f.key} style={{ color: f.color || TEXT_MUTED }}>
          {f.label}: {(f.fmt || fmtOz)(row[f.key])}
        </div>
      ))}
      {extra && extra(row)}
    </div>
  );
}

export function Eli5({ text }) {
  if (!text) return null;
  return <div className="comex-panel-note comex-panel-note--eli5" style={{ color: TEXT_MUTED, marginTop: 6 }}>{text}</div>;
}

export function Caption({ children }) {
  return <div style={{ fontSize: 11, color: TEXT_SUBTLE, margin: "6px 0" }}>{children}</div>;
}

export function WindowSelector({ value, onChange, windows = ["1W", "1M", "3M", "6M", "1Y", "ALL"] }) {
  return (
    <div className="comex-range-selector">
      {windows.map((w) => (
        <button key={w} className={`comex-range-btn${value === w ? " comex-range-btn--active" : ""}`} onClick={() => onChange(w)}>
          {w}
        </button>
      ))}
    </div>
  );
}

// Range control with Custom From/To — drives the SHARED Stock & Flow window
// state (the same one the tab header edits), so every panel follows it.
export function RangeSelector({ value, onChange, customStart, customEnd, onCustomStart, onCustomEnd, windows = ["1M", "3M", "6M", "1Y", "ALL"] }) {
  return (
    <div>
      <div className="comex-range-selector">
        {windows.map((w) => (
          <button key={w} className={`comex-range-btn${value === w ? " comex-range-btn--active" : ""}`} onClick={() => onChange(w)}>{w}</button>
        ))}
        <button className={`comex-range-btn${value === "custom" ? " comex-range-btn--active" : ""}`} onClick={() => onChange("custom")}>Custom</button>
      </div>
      {value === "custom" && (
        <div className="comex-range-selector" style={{ marginTop: 6 }}>
          <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 11, color: TEXT_MUTED }}>
            From <input type="date" value={customStart} onChange={(e) => onCustomStart(e.target.value)} max={customEnd || undefined} />
          </label>
          <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 11, color: TEXT_MUTED }}>
            To <input type="date" value={customEnd} onChange={(e) => onCustomEnd(e.target.value)} min={customStart || undefined} />
          </label>
          {customStart && customEnd && customStart > customEnd && <span style={{ fontSize: 11, color: "#e05252" }}>Start must be before end.</span>}
        </div>
      )}
    </div>
  );
}

export const HATCH_BG = (c) => `repeating-linear-gradient(45deg, ${c}55 0 3px, transparent 3px 6px)`;
export { FLOW_IN_COLOR, FLOW_OUT_COLOR, FLOW_OUT_ELIG_COLOR, FLOW_RELABEL_COLOR, STOCK_REG_COLOR, STOCK_ELIG_COLOR };

// UI_STANDARDS legend: click a row -> that series is highlighted on the chart
// (caller dims the rest via `seriesOpacity`), its explanation opens below, and a
// readout of its value (pinned date if set, else latest real reading) surfaces.
// items: [{ key, label, color, hatch?, eli5, fmt? }] — key = the chart's dataKey.
export function seriesOpacity(clicked, key, base = 1) {
  return clicked && clicked !== key ? base * 0.25 : base;
}

export function ClickLegend({ items, clicked, onClick, rows, pinnedDate }) {
  const item = items.find((i) => i.key === clicked);
  let readout = null;
  if (item && rows?.length) {
    const pin = pinnedDate ? [...rows].reverse().find((r) => r.date <= pinnedDate) : null;
    const rk = item.readKey || item.key;
    const row = pin || [...rows].reverse().find((r) => r[rk] != null) || rows[rows.length - 1];
    readout = (
      <div style={{ marginTop: 6 }}>
        <RowTooltipContent active label={row.date} rows={rows} fields={[{ key: rk, label: item.label, color: item.color, fmt: item.fmt }]} />
      </div>
    );
  }
  return (
    <div>
      <div className="comex-legend-list comex-legend-list--horizontal">
        {items.map((l) => (
          <button key={l.key} className="legend-btn-row" onClick={() => onClick(clicked === l.key ? null : l.key)}
            style={{ background: "none", border: "none", cursor: "pointer", padding: 0 }}>
            <span className="comex-legend-item" style={{ opacity: seriesOpacity(clicked, l.key) }}>
              <span className="comex-legend-swatch" style={l.hatch ? { background: HATCH_BG(l.color), border: `1px solid ${l.color}` } : { background: l.color }} />
              {l.label}
            </span>
          </button>
        ))}
      </div>
      {item && <Eli5 text={item.eli5} />}
      {readout}
    </div>
  );
}
