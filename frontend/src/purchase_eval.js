// Purchase Evaluator math (specs/purchase-evaluator-spec.md). Pure — no
// React, no imports — so it runs under plain node in purchase_eval.test.mjs.
//
// spent/oz: the whole metal's existing position (every Ag or every Au item,
// never the tab's filters). price is all-in (shipping/tax included).
// Nulls, never zeros: a missing input leaves the figures that need it null.

function num(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

export function evaluatePurchase({ spent, oz, qty, unitOz, price, spot }) {
  spent = num(spent); oz = num(oz); qty = num(qty); unitOz = num(unitOz);
  price = num(price); spot = num(spot);
  const out = {
    ozNew: null, costPerOz: null,
    dcaNow: null, dcaAfter: null, dcaChange: null, dcaChangePct: null, direction: null,
    shareOfPile: null, dcaNeutralPrice: null,
    meltNew: null, premiumUsd: null, premiumPerOz: null, premiumPct: null,
  };
  if (qty === null || qty <= 0 || unitOz === null || unitOz <= 0) return out;
  out.ozNew = qty * unitOz;
  const hasPile = spent !== null && oz !== null && oz > 0;
  if (hasPile) {
    out.dcaNow = spent / oz;
    out.dcaNeutralPrice = out.dcaNow * out.ozNew;
  }
  out.shareOfPile = out.ozNew / ((hasPile ? oz : 0) + out.ozNew);
  if (spot !== null && spot > 0) out.meltNew = out.ozNew * spot;
  if (price === null || price < 0) return out;

  out.costPerOz = price / out.ozNew;
  out.dcaAfter = hasPile ? (spent + price) / (oz + out.ozNew) : out.costPerOz;
  if (hasPile) {
    out.dcaChange = out.dcaAfter - out.dcaNow;
    out.dcaChangePct = out.dcaNow ? (out.dcaChange / out.dcaNow) * 100 : null;
    // Direction is judged at display rounding (cents), so a sub-cent move
    // reads as unchanged rather than a colored ±$0.00.
    const cents = Math.round(out.dcaChange * 100);
    out.direction = cents < 0 ? "down" : cents > 0 ? "up" : "flat";
  }
  if (out.meltNew !== null) {
    out.premiumUsd = price - out.meltNew;
    out.premiumPerOz = out.premiumUsd / out.ozNew;
    out.premiumPct = (out.premiumUsd / out.meltNew) * 100;
  }
  return out;
}
