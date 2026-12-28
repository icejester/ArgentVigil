import { useCallback, useEffect, useMemo, useState } from "react";
import { apiFetch } from "./api_client";
import { FORCE_REFRESH_EVENT } from "./refresh_controls";
import { usePinnedDate } from "./pinned_date_context";
import { TEXT_MUTED, TEXT_SUBTLE } from "./palette";
import {
  MOVEMENT_LEGEND, baseVaultName, vaultLabel, fmtOz, fmtSignedOz, Eli5, Caption, HATCH_BG,
  STOCK_REG_COLOR, STOCK_ELIG_COLOR, FLOW_IN_COLOR, FLOW_OUT_COLOR, FLOW_RELABEL_COLOR,
} from "./stock_flow_shared";

// Stock & Flow Story #2: each COMEX vault as a registered | eligible bar with
// the day's movement beside it, split by type (physical in/out vs. relabel).
// Reads /api/vault-flow/db (line items persisted from the first fetch on; no
// upstream backfill). Click a vault to open its dossier.

const DIR_TEXT = { reg_to_elig: "registered → eligible", elig_to_reg: "eligible → registered" };

function movementChips(r) {
  if (r.movement == null) {
    return [<span key="na" style={{ color: TEXT_SUBTLE }}>line items not reported</span>];
  }
  const chips = [];
  const p = r.physical_net_oz;
  if (p) {
    chips.push(
      <span key="p" style={{ color: p > 0 ? FLOW_IN_COLOR : FLOW_OUT_COLOR }}>
        {p > 0 ? "▲" : "▼"} {fmtOz(Math.abs(p))} {p > 0 ? "received" : "withdrawn"}
      </span>
    );
  }
  if (r.relabel_oz) {
    chips.push(
      <span key="r" style={{ color: FLOW_RELABEL_COLOR }}>
        ⇄ {fmtOz(r.relabel_oz)} relabeled {DIR_TEXT[r.relabel_direction] || ""}
      </span>
    );
  }
  if (!p && !r.relabel_oz) chips.push(<span key="f" style={{ color: TEXT_SUBTLE }}>no movement</span>);
  if (r.reconciles === false) {
    chips.push(
      <span key="w" style={{ color: FLOW_RELABEL_COLOR }} title="Reported line items don't add up to the day's change">
        ⚠ doesn't reconcile
      </span>
    );
  }
  return chips;
}

export default function VaultMovementPanel({ metal, onOpenDossier }) {
  const { pinnedDate } = usePinnedDate();
  const [rows, setRows] = useState(null);
  const [error, setError] = useState(null);
  const [sortBy, setSortBy] = useState("movement");
  const [clickedKey, setClickedKey] = useState(null);

  const load = useCallback(async () => {
    try {
      const r = await apiFetch(`/api/vault-flow/db?metal=${metal}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setRows((await r.json()).data ?? []);
      setError(null);
    } catch (e) {
      setError(e.message);
    }
  }, [metal]);

  useEffect(() => {
    setRows(null);
    load();
    window.addEventListener(FORCE_REFRESH_EVENT, load);
    return () => window.removeEventListener(FORCE_REFRESH_EVENT, load);
  }, [load]);

  const dates = useMemo(() => [...new Set((rows || []).map((r) => r.report_date))].sort(), [rows]);
  const latest = dates[dates.length - 1] || null;
  // Exact-match rule, like VaultSnapshotPanel: a pin only applies if this panel has that report date.
  const pinApplies = pinnedDate && dates.includes(pinnedDate);
  const activeDate = pinApplies ? pinnedDate : latest;

  const dayRows = useMemo(() => {
    const day = (rows || []).filter((r) => r.report_date === activeDate);
    const keyed = day.map((r) => ({
      ...r,
      _move: Math.abs(r.physical_net_oz ?? 0),
      _relabel: r.relabel_oz ?? 0,
    }));
    keyed.sort((a, b) =>
      sortBy === "level"
        ? (b.total_today ?? 0) - (a.total_today ?? 0)
        : b._move - a._move || b._relabel - a._relabel || (b.total_today ?? 0) - (a.total_today ?? 0)
    );
    return keyed;
  }, [rows, activeDate, sortBy]);

  const maxTotal = Math.max(1, ...dayRows.map((r) => r.total_today ?? 0));
  const maxMove = Math.max(1, ...dayRows.map((r) => Math.max(r._move, r._relabel)));
  const dim = (key) => (clickedKey && clickedKey !== key ? 0.3 : 1);
  const clicked = MOVEMENT_LEGEND.find((l) => l.key === clickedKey);

  if (error) return <div className="comex-error">Vault movement: {error}</div>;
  if (rows == null) return <div className="comex-loading">Loading vault movement…</div>;
  if (!dayRows.length) {
    return <Caption>No vault line items persisted yet — they accumulate from the first fetch on (the upstream has no history to backfill).</Caption>;
  }
  const activityDate = dayRows[0].activity_date;

  return (
    <div>
      <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap", marginBottom: 6 }}>
        <span style={{ color: TEXT_MUTED, fontSize: 12 }}>
          Report {activeDate}
          {activityDate && <> · movement on {activityDate}</>}
          {pinnedDate && !pinApplies && (
            <span style={{ color: FLOW_RELABEL_COLOR }}> · no line items for pinned {pinnedDate}; showing latest</span>
          )}
        </span>
        <span className="comex-range-selector" style={{ marginLeft: "auto" }}>
          {[["movement", "Largest movement"], ["level", "Largest stock"]].map(([k, label]) => (
            <button key={k} className={`comex-range-btn${sortBy === k ? " comex-range-btn--active" : ""}`} onClick={() => setSortBy(k)}>
              {label}
            </button>
          ))}
        </span>
      </div>

      <div className="comex-legend-list comex-legend-list--horizontal">
        {MOVEMENT_LEGEND.map((l) => (
          <button
            key={l.key}
            className="legend-btn-row"
            onClick={() => setClickedKey(clickedKey === l.key ? null : l.key)}
            style={{ background: "none", border: "none", cursor: "pointer", padding: 0 }}
          >
            <span className="comex-legend-item" style={{ opacity: dim(l.key) }}>
              <span className="comex-legend-swatch" style={l.key === "relabel"
                ? { background: HATCH_BG(l.color), border: `1px solid ${l.color}` }
                : { background: l.color }} />
              {l.legendLabel}
            </span>
          </button>
        ))}
      </div>
      {clicked && <Eli5 text={clicked.eli5} />}

      <div style={{ marginTop: 8 }}>
        {dayRows.map((r) => {
          const regW = ((r.reg_today ?? 0) / maxTotal) * 100;
          const eligW = ((r.elig_today ?? 0) / maxTotal) * 100;
          const p = r.physical_net_oz ?? 0;
          return (
            <div key={r.depository} style={{ display: "grid", gridTemplateColumns: "minmax(150px, 1.1fr) minmax(180px, 2fr) minmax(200px, 2fr)", gap: 12, alignItems: "center", padding: "6px 0", borderBottom: "1px solid #232938" }}>
              <div>
                <button className="mm-link" style={{ background: "none", border: "none", padding: 0, cursor: "pointer", textAlign: "left", font: "inherit" }}
                  onClick={() => onOpenDossier?.(baseVaultName(r.depository))} title="Open vault dossier">
                  {vaultLabel(r.depository)}
                </button>
                <div style={{ fontSize: 11, color: TEXT_SUBTLE }}>{fmtOz(r.total_today)} total</div>
              </div>
              <div title={`Registered ${fmtOz(r.reg_today)} · Eligible ${fmtOz(r.elig_today)}`}>
                <div style={{ display: "flex", height: 14, background: "#1a1f2b" }}>
                  <div style={{ width: `${regW}%`, background: STOCK_REG_COLOR, opacity: dim("registered") }} />
                  <div style={{ width: `${eligW}%`, background: STOCK_ELIG_COLOR, opacity: dim("eligible") }} />
                </div>
                <div style={{ fontSize: 11, color: TEXT_SUBTLE }}>
                  Reg {fmtOz(r.reg_today)} · Elig {fmtOz(r.elig_today)}
                </div>
              </div>
              <div>
                {/* two thin bars: physical (solid, signed) and relabel (outlined/hatched) */}
                <div style={{ display: "flex", height: 6, marginBottom: 3, opacity: dim("physical") }}>
                  <div style={{ width: `${(Math.abs(p) / maxMove) * 100}%`, background: p > 0 ? FLOW_IN_COLOR : FLOW_OUT_COLOR }} />
                </div>
                <div style={{ display: "flex", height: 6, marginBottom: 3, opacity: dim("relabel") }}>
                  <div style={{ width: `${((r.relabel_oz ?? 0) / maxMove) * 100}%`, background: HATCH_BG(FLOW_RELABEL_COLOR), border: r.relabel_oz ? `1px solid ${FLOW_RELABEL_COLOR}` : "none" }} />
                </div>
                <div style={{ fontSize: 12, display: "flex", gap: 10, flexWrap: "wrap" }}>{movementChips(r)}</div>
              </div>
            </div>
          );
        })}
      </div>
      <Caption>
        Physical in/out is exact from each vault's own totals. A relabel moves no metal. Delivery notices are
        by clearing firm, not vault, and are not linked to any vault's movement here. Line items accumulate from the
        first fetch — there is no earlier history.
      </Caption>
    </div>
  );
}
