import { useMemo, useState } from "react";
import { useGet, useGetAll } from "./api";
import { indexLens, lensRow, lensGroupTotals } from "../stack_lens_core";
import { Screen, Loading, GlanceRow, Caveat } from "./ui";
import { fmtUsd, fmtSignedUsd, fmtSignedPct, fmtOz, DASH } from "./stats";

// Stack (mobile-spec.md Section 7): read-only. The pile at a glance, then a
// per-purchase-date view of what each buy did. Descriptive only.

const sign = (v) => (v == null || v === 0 ? "" : v > 0 ? "m-pos" : "m-neg");
const arrow = (v) => (v == null ? "" : v > 0 ? "▲ " : v < 0 ? "▼ " : "");

// Stack Lens (specs/stack-lens-spec.md): USD | Gold | Silver re-denominates
// Paid / Melt at spot / Change. USD is the existing view, unchanged; Gold and
// Silver swap the summary and the two metal rows to that lens. All piece math
// is server-side (/api/stack/lens/db); only roll-ups are done here.
const LENS_BUTTONS = [["usd", "USD"], ["gold", "Gold"], ["silver", "Silver"]];
const G_PER_OZT = 31.1034768;
const tone = (c) => (c === "positive" ? "up" : c === "negative" ? "down" : undefined);
const cls = (c) => (c === "positive" ? "m-pos" : c === "negative" ? "m-neg" : "");

function lensAmt(v, lens, grams) {
  if (v == null) return DASH;
  if (lens === "usd") return fmtUsd(v);
  if (lens === "gold") {
    return grams
      ? `${(v * G_PER_OZT).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} g`
      : `${v.toLocaleString("en-US", { minimumFractionDigits: 4, maximumFractionDigits: 4 })} oz`;
  }
  return `${v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} oz`;
}

function sumPaid(rows) {
  // Null (not a partial sum) if any purchase has no recorded price.
  if (rows.length === 0 || rows.some((r) => r.paid == null)) return null;
  return rows.reduce((s, r) => s + r.paid, 0);
}

function AcqCard({ a, onTap }) {
  return (
    <button type="button" className="m-acq m-acq--btn" onClick={onTap}>
      <div className="m-acq-head"><span>{a.date}</span><span aria-hidden="true">›</span></div>
      <div className="m-kv"><span>Bought</span><span>{fmtOz(a.oz)} for {fmtUsd(a.paid)}</span></div>
      <div className="m-kv"><span>Paid vs. that day's market</span>
        <span>{a.premium_per_oz == null ? DASH : <>{fmtSignedUsd(a.premium_per_oz)}/oz ({fmtSignedPct(a.premium_pct)})</>}</span></div>
      <div className="m-kv"><span>Average cost, before → after</span>
        <span>{fmtUsd(a.dca_before)} → {fmtUsd(a.dca_after)}</span></div>
      <div className="m-kv"><span>Change in average cost</span>
        <span>{a.dca_change == null ? DASH : <>{arrow(a.dca_change)}{fmtSignedUsd(a.dca_change)}/oz</>}</span></div>
      <div className="m-kv"><span>This purchase today</span>
        <span className={sign(a.now_gain)}>{a.now_gain == null ? DASH : <>{fmtSignedUsd(a.now_gain)} ({fmtSignedPct(a.now_gain_pct)})</>}</span></div>
    </button>
  );
}

export default function Stack() {
  const [screen, setScreen] = useState(null); // {metal} | {metal, date}
  const [lens, setLens] = useState("usd"); // always opens in USD
  const [grams, setGrams] = useState(false);
  const state = useGetAll(["/api/stack/summary/db", "/api/stack/acquisitions/db"]);
  const lensRes = useGet("/api/stack/lens/db");
  const lensState = useMemo(() => (lensRes.data ? indexLens(lensRes.data) : null), [lensRes.data]);
  const inLens = lens !== "usd" && !!lensState;
  const L = (id) => (inLens ? lensRow(lensState, lens, id) : undefined);
  const amt = (v) => lensAmt(v, lens, grams);

  const lensBar = (
    <>
      <div className="m-seg" role="group" aria-label="Stack lens">
        {LENS_BUTTONS.map(([k, l]) => (
          <button key={k} type="button" className={"m-seg-btn" + (lens === k ? " m-seg-btn--on" : "")} aria-pressed={lens === k} onClick={() => setLens(k)}>{l}</button>
        ))}
      </div>
      {lensRes.error && <div className="m-sub">Lens unavailable ({lensRes.error}).</div>}
      {lensState && lens !== "usd" && (
        <div className="m-sub">
          GSR {lensState.data.gsr == null ? DASH : lensState.data.gsr.toFixed(1)} · Gold {fmtUsd(lensState.data.spot.gold)} · Silver {fmtUsd(lensState.data.spot.silver)}
        </div>
      )}
      {lens === "gold" && (
        <label className="m-sub" style={{ display: "flex", alignItems: "center", gap: 8, minHeight: 44 }}>
          <input type="checkbox" checked={grams} onChange={(e) => setGrams(e.target.checked)} /> Gold in grams
        </label>
      )}
    </>
  );

  return (
    <Loading state={state}>
      {state.data && (() => {
        const [sum, acq] = state.data;
        const META = {
          silver: { label: "Silver", oz: sum.total_silver_oz, value: sum.value_by_metal?.silver, spot: sum.spot_silver },
          gold: { label: "Gold", oz: sum.total_gold_oz, value: sum.value_by_metal?.gold, spot: sum.spot_gold },
        };

        if (screen?.date) {
          const a = acq[screen.metal].find((x) => x.date === screen.date);
          return (
            <Screen title={`${META[screen.metal].label} · ${screen.date}`} onBack={() => setScreen({ metal: screen.metal })}>
              {a?.purchases.map((p) => (
                <div className="m-acq" key={p.id}>
                  <div className="m-acq-head"><span>{p.description ?? "Item"}</span></div>
                  <div className="m-kv"><span>Series</span><span>{p.series ?? DASH}</span></div>
                  <div className="m-kv"><span>Count</span><span>{p.count ?? DASH}</span></div>
                  <div className="m-kv"><span>Weight</span><span>{fmtOz(p.oz)}</span></div>
                  {(() => {
                    // Price paid is always cash; the purchase-date GSR (gold ÷ silver spot) sits beside it.
                    const g = lensState ? lensRow(lensState, "usd", p.id) : undefined;
                    return (
                      <div className="m-kv"><span>Price paid</span>
                        <span>{fmtUsd(p.purchase_price)}{g?.gsr_at_purchase != null && <> (GSR {g.gsr_approx ? "≈" : ""}{g.gsr_at_purchase.toFixed(1)})</>}</span></div>
                    );
                  })()}
                  {inLens && (() => {
                    const r = L(p.id);
                    return (
                      <>
                        <div className="m-kv"><span>Melt at spot ({lens})</span><span className={cls(r?.melt_color)}>{amt(r?.melt)}</span></div>
                        <div className="m-kv"><span>Change</span><span>{r?.approx && r.change_pct != null ? "≈ " : ""}{fmtSignedPct(r?.change_pct)}</span></div>
                      </>
                    );
                  })()}
                </div>
              ))}
            </Screen>
          );
        }

        if (screen?.metal) {
          const meta = META[screen.metal];
          const rows = acq[screen.metal];
          return (
            <Screen title={`${meta.label} · acquisitions`} onBack={() => setScreen(null)} sub="Newest first. One row per purchase date.">
              {rows.length === 0 && <div className="m-empty">No dated purchases.</div>}
              {rows.map((a) => <AcqCard key={a.date} a={a} onTap={() => setScreen({ metal: screen.metal, date: a.date })} />)}
              {inLens && <Caveat>Acquisition detail is shown in dollars; open a purchase date to see its {lens} figures.</Caveat>}
              <Caveat>"Paid vs. that day's market" compares your price per ounce with that day's real daily close, so a positive number is what you paid above the market and a negative one is what you paid below it. "Change in average cost" is the pile's cost per ounce after this buy minus before it. Neither is a judgment of the buy. Gain or loss today uses live spot melt value.</Caveat>
            </Screen>
          );
        }

        const metalRow = (k) => {
          const meta = META[k];
          if (!meta.oz) return null;
          if (inLens) {
            const ids = lensState.data.pieces.filter((p) => p.metal === k).map((p) => p.id);
            const t = lensGroupTotals(ids, lensState, lens);
            if (!t) return null;
            return (
              <GlanceRow
                key={k}
                label={`${meta.label} · ${fmtOz(meta.oz)}`}
                value={amt(t.melt)}
                tone={tone(t.melt_color)}
                sub={<>Paid {fmtUsd(t.paid_usd)} · {t.approx && t.change_pct != null ? "≈ " : ""}{fmtSignedPct(t.change_pct)}{t.pieces_with_paid < t.pieces_total ? ` (${t.pieces_with_paid} of ${t.pieces_total} pieces)` : ""}</>}
                asOf={meta.spot != null ? `spot ${fmtUsd(meta.spot)}/oz` : undefined}
                onTap={() => setScreen({ metal: k })}
              />
            );
          }
          const paid = sumPaid(acq[k]);
          const diff = paid != null && meta.value != null ? meta.value - paid : null;
          return (
            <GlanceRow
              key={k}
              label={`${meta.label} · ${fmtOz(meta.oz)}`}
              value={meta.value != null ? fmtUsd(meta.value) : DASH}
              sub={<>Paid {fmtUsd(paid)} · <span className={sign(diff)}>{diff == null ? DASH : `${fmtSignedUsd(diff)} (${fmtSignedPct(paid ? (diff / paid) * 100 : null)})`}</span></>}
              asOf={meta.spot != null ? `spot ${fmtUsd(meta.spot)}/oz` : undefined}
              onTap={() => setScreen({ metal: k })}
            />
          );
        };
        const lt = inLens ? lensState.data.lenses[lens].total : null;
        const leftOut = lt ? lt.pieces_total - lt.pieces_with_paid : 0;
        const ofM = leftOut > 0 ? ` (${lt.pieces_with_paid} of ${lt.pieces_total} pieces)` : "";
        return (
          <>
            <h2 className="m-h2">Stack</h2>
            {lensBar}
            {inLens ? (
              <div className="m-acq">
                <div className="m-kv"><span>Melt at spot</span><span className={cls(lt.melt_color)}><b>{amt(lt.melt)}</b></span></div>
                <div className="m-kv"><span>Paid</span><span>{fmtUsd(lt.paid_usd)}</span></div>
                <div className="m-kv"><span>Change{ofM}</span><span>{fmtSignedPct(lt.change_pct)}</span></div>
              </div>
            ) : (
            <div className="m-acq">
              <div className="m-kv"><span>Current value</span><span><b>{fmtUsd(sum.total_current_value)}</b></span></div>
              <div className="m-kv"><span>Paid</span><span>{fmtUsd(sum.total_spent)}</span></div>
              <div className="m-kv"><span>Difference</span>
                <span className={sign(sum.total_unrealized_gain)}>{sum.total_unrealized_gain == null ? DASH : `${fmtSignedUsd(sum.total_unrealized_gain)} (${fmtSignedPct(sum.total_unrealized_gain_pct)})`}</span></div>
            </div>
            )}
            {metalRow("silver")}
            {metalRow("gold")}
            {inLens ? (
              <Caveat>
                {leftOut > 0 && `Change leaves out ${leftOut} ${leftOut === 1 ? "piece" : "pieces"} with no purchase-date spot; paid and melt include all ${lt.pieces_total}. `}
                Melt is fine weight × spot, before any dealer discount. Paid is always the cash price as entered; the GSR beside it is gold ÷ silver spot on the purchase date, and Change compares melt with what that cash bought in the lens metal then. A piece measured in its own metal is uncolored, because its melt can't move there. ≈ marks a purchase-date spot taken from that day's close, not the price at the moment of purchase. Lens figures exclude numismatic value.
              </Caveat>
            ) : (
              <Caveat>The metal rows are melt value at live spot. The stack total also includes any numismatic value entered on desktop.</Caveat>
            )}
          </>
        );
      })()}
    </Loading>
  );
}
