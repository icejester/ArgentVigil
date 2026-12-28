// Stack Lens (specs/stack-lens-spec.md): one USD | Gold | Silver toggle that
// re-denominates the Stack table's own columns — Paid, Melt at spot, Change —
// per piece, per group and in total. Piece math is server-side
// (GET /api/stack/lens/db -> stack.compute_lens); this module fetches it,
// formats/colors it, and rolls piece values up for groups. Descriptive only:
// no signals, no thresholds, no recommendations.
import { useEffect, useMemo, useState } from "react";
import { apiFetch } from "./api_client";
import { WIN_COLOR, LOSS_COLOR } from "./money_supply_shared";
import { indexLens, lensRow, lensGroupTotals } from "./stack_lens_core";

// Re-exported so existing imports (stack_tracker.jsx) keep working.
export { lensRow, lensGroupTotals };

const G_PER_OZT = 31.1034768;
const LENS_BUTTONS = [
  { key: "usd", label: "USD" },
  { key: "gold", label: "Gold" },
  { key: "silver", label: "Silver" },
];
const POLL_MS = 60_000;

const dash = (v) => v === null || v === undefined;

export function fmtLensAmount(v, lens, grams) {
  if (dash(v)) return "—";
  if (lens === "usd") return v.toLocaleString(undefined, { style: "currency", currency: "USD" });
  if (lens === "gold") {
    return grams
      ? `${(v * G_PER_OZT).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} g`
      : `${v.toLocaleString(undefined, { minimumFractionDigits: 4, maximumFractionDigits: 4 })} oz`;
  }
  return `${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} oz`;
}

export function fmtLensChange(v) {
  if (dash(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(1)}%`;
}

// "positive"/"negative" are decided on the ROUNDED change with the own-metal
// rule first, so color can never disagree with the printed sign.
export function lensMeltStyle(color) {
  if (color === "positive") return { color: WIN_COLOR };
  if (color === "negative") return { color: LOSS_COLOR };
  return undefined;
}

// Fetches the lens read-model for exactly the pieces shown. `ids` is the
// filtered item ids; the filter is omitted when everything is showing.
export function useLens(ids, totalCount, version) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const idsParam = useMemo(
    () => (ids.length === totalCount ? "" : `?ids=${[...ids].sort((a, b) => a - b).join(",")}`),
    [ids, totalCount]
  );

  useEffect(() => {
    let cancelled = false;
    if (ids.length === 0) {
      setData(null);
      return undefined;
    }
    const load = () =>
      apiFetch(`/api/stack/lens/db${idsParam}`)
        .then((r) => r.json())
        .then((d) => {
          if (cancelled) return;
          if (!d.success) throw new Error(d.detail || "lens request failed");
          setData(d.data);
          setError(null);
        })
        .catch((e) => !cancelled && setError(e.message));
    load();
    const t = setInterval(load, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(t);
    };
  }, [idsParam, version]); // eslint-disable-line react-hooks/exhaustive-deps

  return useMemo(() => {
    if (!data) return { data: null, error };
    return { ...indexLens(data), error };
  }, [data, error]);
}

// The compact control + stack-total bar that sits above the table.
export function LensBar({ lensState, lens, setLens, grams, setGrams, onBackfilled }) {
  const data = lensState?.data;
  const total = data?.lenses?.[lens]?.total;
  const f = (v) => fmtLensAmount(v, lens, grams);
  const fmtSpot = (v) => (dash(v) ? "—" : v.toLocaleString(undefined, { style: "currency", currency: "USD" }));
  const leftOut = total ? total.pieces_total - total.pieces_with_paid : 0;
  const usdPartial = total ? total.pieces_with_paid_usd < total.pieces_total : false;
  const excludedN = (data?.excluded?.bimetallic || 0) + (data?.excluded?.no_weight || 0);
  const [backfilling, setBackfilling] = useState(false);

  // Fills only BLANK purchase-date spots from daily closes; never overwrites a
  // captured or hand-entered value (server-enforced).
  async function backfill() {
    setBackfilling(true);
    try {
      await apiFetch("/api/stack/spots/backfill", { method: "POST" });
      onBackfilled?.();
    } finally {
      setBackfilling(false);
    }
  }

  return (
    <div style={{ margin: "8px 0" }}>
      <div className="research-input-row" style={{ flexWrap: "wrap", alignItems: "center", gap: 12 }}>
        <div className="comex-range-selector" role="group" aria-label="Stack lens">
          {LENS_BUTTONS.map((b) => (
            <button
              key={b.key}
              type="button"
              aria-pressed={lens === b.key}
              className={`comex-range-btn${lens === b.key ? " comex-range-btn--active" : ""}`}
              onClick={() => setLens(b.key)}
            >
              {b.label}
            </button>
          ))}
        </div>
        {data && (
          <>
            <span title="Current gold ÷ silver spot, from the same feed as the header ticker">
              <span className="comex-panel-note">GSR </span>
              {dash(data.gsr) ? "—" : data.gsr.toFixed(1)}
            </span>
            <span className="comex-panel-note">
              Gold {fmtSpot(data.spot.gold)} · Silver {fmtSpot(data.spot.silver)}
            </span>
          </>
        )}
        {lens === "gold" && (
          <label className="form-inline-label">
            <input type="checkbox" checked={grams} onChange={(e) => setGrams(e.target.checked)} /> Gold in grams
          </label>
        )}
        {lensState?.error && <span className="comex-panel-note">Lens unavailable: {lensState.error}</span>}
      </div>
      {total && (
        <div className="comex-panel-note" style={{ marginTop: 4 }}>
          Stack — Paid {fmtLensAmount(total.paid_usd, "usd")}
          {usdPartial ? ` (${total.pieces_with_paid_usd} of ${total.pieces_total} pieces)` : ""} · Melt at spot{" "}
          <span style={lensMeltStyle(total.melt_color)}>{f(total.melt)}</span> · Change {fmtLensChange(total.change_pct)}
          {leftOut > 0 ? ` (${total.pieces_with_paid} of ${total.pieces_total} pieces)` : ""}
          {leftOut > 0 && (
            <>
              <br />
              Change leaves out {leftOut} {leftOut === 1 ? "piece" : "pieces"} with no purchase-date spot. Paid and melt include all{" "}
              {total.pieces_total}.{" "}
              <button type="button" onClick={backfill} disabled={backfilling}>
                {backfilling ? "Filling…" : "Fill from daily closes"}
              </button>
            </>
          )}
        </div>
      )}
      <div className="comex-panel-note" style={{ marginTop: 2 }}>
        Melt is fine weight × spot, before any dealer discount. Paid is always the cash price as entered (may include shipping,
        tax or fees), with the gold ÷ silver ratio on the purchase date beside it; Change compares melt with what that cash
        bought in the lens metal at the purchase-date spot. Melt is uncolored for a piece measured in its own metal. ≈ marks a purchase-date
        spot taken from that day's close, not the price at the moment of purchase.
        {excludedN > 0 && ` ${excludedN} piece${excludedN === 1 ? "" : "s"} (bimetallic or no weight) not in any lens.`}
      </div>
    </div>
  );
}
