// Pure Stack Lens helpers shared by desktop (stack_lens.jsx) and mobile
// (mobile/stack.jsx). No React, no formatting, no imports — so the phone
// bundle doesn't pull in desktop code. Piece-level math is server-side
// (stack.compute_lens via GET /api/stack/lens/db); this only indexes the
// response and rolls pieces up into groups.

const dash = (v) => v === null || v === undefined;

// Index a /stack/lens/db payload for O(1) lookups.
export function indexLens(data) {
  const rowsByLens = {};
  for (const lens of Object.keys(data.lenses)) {
    rowsByLens[lens] = new Map(data.lenses[lens].rows.map((r) => [r.id, r]));
  }
  const metalById = new Map(data.pieces.map((p) => [p.id, p.metal]));
  return { data, rowsByLens, metalById };
}

// One lens value per piece: {paid, melt, change_pct, melt_color, approx} or
// undefined (piece not in the lens — e.g. bimetallic).
export function lensRow(lensState, lens, id) {
  return lensState?.rowsByLens?.[lens]?.get(id);
}

// Group roll-up. Mirrors stack.compute_lens's totals exactly (Story #3 /
// Rule B): convert each piece, then sum; Change compares Paid with the melt
// of the SAME pieces that have a Paid value; an own-metal-only comparison is
// uncolored. If compute_lens's rules change, change this with it.
export function lensGroupTotals(ids, lensState, lens) {
  const rows = ids.map((id) => lensRow(lensState, lens, id)).filter(Boolean);
  if (rows.length === 0) return null;
  const melt = rows.some((r) => dash(r.melt)) ? null : rows.reduce((s, r) => s + r.melt, 0);
  const withPaid = rows.filter((r) => !dash(r.paid) && !dash(r.melt));
  const paid = withPaid.length ? withPaid.reduce((s, r) => s + r.paid, 0) : null;
  // Price paid is always shown in cash: sum of the dollars actually paid.
  const usdRows = rows.filter((r) => !dash(r.paid_usd));
  const paid_usd = usdRows.length ? usdRows.reduce((s, r) => s + r.paid_usd, 0) : null;
  const matched = withPaid.reduce((s, r) => s + r.melt, 0);
  const change = paid ? Math.round((matched / paid - 1) * 1000) / 10 : null;
  const allOwn = withPaid.length > 0 && withPaid.every((r) => lensState.metalById.get(r.id) === lens);
  let color = null;
  if (!allOwn && paid !== null && change !== null && change !== 0) color = change > 0 ? "positive" : "negative";
  return {
    paid, paid_usd, melt, change_pct: change, melt_color: color,
    approx: withPaid.some((r) => r.approx),
    pieces_with_paid: withPaid.length,
    pieces_total: rows.length,
  };
}
