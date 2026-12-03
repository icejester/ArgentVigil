// Shared date helpers for cross-chart pin behavior.

// The canonical "pin-snap" variant of AV's nearest-date conventions (see
// CLAUDE.md's Cross-cutting data conventions section): nearest real row
// date on/before pinnedDate, falling back to the nearest row after it if
// the pin predates that chart's own data. Needed because Recharts'
// category-axis ReferenceLine only renders when its x= value exists
// verbatim in that chart's own dataset — each chart snaps a shared
// pinnedDate onto its own date grid before drawing the line, so a pin set
// by clicking one chart still appears on charts with different date grids
// (weekly vs. daily vs. monthly-resampled) at the closest date each one
// actually has, rather than not at all.
export function nearestRowDate(rows, pinnedDate) {
  if (!rows || rows.length === 0 || !pinnedDate) return null;
  let best = null;
  for (const row of rows) {
    if (row.date <= pinnedDate) best = row.date;
  }
  if (best != null) return best;
  return rows[0]?.date ?? null;
}

// Evenly-spaced subset of a series' `date` values for a Recharts category
// X-axis, capped at maxTicks — the exact date is already on the tooltip,
// so a chart never needs a tick per row. The `|| 1` guards a series
// shorter than maxTicks (where Math.floor(len/n) would be 0 → i % 0 is
// NaN → zero ticks rendered). Was independently defined three times
// (comex_inventory.jsx, money_supply_shared.js, an inline copy in
// silver_cot_tracker.jsx's CombinedChart) before this consolidation.
export function xTicks(data, maxTicks = 8) {
  if (!data || data.length === 0) return [];
  const n = Math.min(data.length, maxTicks);
  const step = Math.floor(data.length / n) || 1;
  return data.filter((_, i) => i % step === 0).map((r) => r.date);
}

// Money Management's panel-wide 2Y/5Y/10Y/20Y/Custom window selector,
// resolved to a since/until pair. Client-side filtering only — the panels
// that use this (TransmissionPanel, OperationalFlowPanel, FedBankGrowthPanel)
// each fetch their own full dataset once and filter locally rather than
// round-tripping the server per window change, same pattern CoT's own
// panel-wide selector uses for its charts. Originally defined once inline
// in money_management.jsx for OperationalFlowPanel; lifted here so
// fed_bank_growth_panel.jsx (an extracted sibling file) can share it rather
// than duplicating a second copy.
export function windowToSinceUntil(window_, customStart, customEnd) {
  if (window_ === "custom") {
    if (!customStart || !customEnd || customStart > customEnd) return { since: null, until: null, incomplete: true };
    return { since: customStart, until: customEnd, incomplete: false };
  }
  const years = { "2y": 2, "5y": 5, "10y": 10, "20y": 20 }[window_];
  if (years == null) return { since: null, until: null, incomplete: false };
  const since = new Date();
  since.setFullYear(since.getFullYear() - years);
  return { since: since.toISOString().slice(0, 10), until: null, incomplete: false };
}

export function inDateRange(dateStr, since, until) {
  if (since != null && dateStr < since) return false;
  if (until != null && dateStr > until) return false;
  return true;
}

// Shared range-picker/live-toggle constants for any tick-resolution price
// chart reading /api/prices/db/ticks (its since/until params). Originally
// defined once inline in silver_cot_tracker.jsx's MetalPriceHistoryChart,
// then lifted here when App.jsx's always-on-every-tab HeaderTicker grew
// the same picker — one definition, both consumers, rather than a second
// drifting copy of the window list or the poll interval.
export const PRICE_HISTORY_WINDOWS = [
  { label: "6H", ms: 6 * 60 * 60 * 1000 },
  { label: "24H", ms: 24 * 60 * 60 * 1000 },
  { label: "7D", ms: 7 * 24 * 60 * 60 * 1000 },
  { label: "1M", ms: 30 * 24 * 60 * 60 * 1000 },
  { label: "3M", ms: 90 * 24 * 60 * 60 * 1000 },
  { label: "1Y", ms: 365 * 24 * 60 * 60 * 1000 },
  { label: "All", ms: null },
];
// Matches the backend fast-tier's own ~60s spot_price write cadence
// (backend/sources.py's fast_interval_s) — polling faster than this just
// re-reads the same latest persisted row, polling slower defeats "live."
export const PRICE_LIVE_POLL_MS = 60 * 1000;

// Stock & Flow's shared 1W/1M/3M/6M/1Y/ALL/custom window filter over rows with
// a `date` field. Was a private copy in comex_inventory.jsx; lifted here so the
// Stock & Flow panels in their own files share one implementation.
export function filterBySFWindow(data, window_, customStart, customEnd) {
  if (!data) return data;
  if (window_ === "custom") {
    if (!customStart || !customEnd || customStart > customEnd) return data;
    return data.filter((r) => r.date >= customStart && r.date <= customEnd);
  }
  if (window_ === "ALL") return data;
  const cutoffs = { "1W": 7, "1M": 30, "3M": 90, "6M": 180, "1Y": 365 };
  const days = cutoffs[window_];
  if (!days) return data;
  const cutoff = new Date(Date.now() - days * 86400000).toISOString().slice(0, 10);
  return data.filter((r) => r.date >= cutoff);
}
