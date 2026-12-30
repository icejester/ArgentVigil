// Run: node frontend/src/purchase_eval.test.mjs
import assert from "node:assert/strict";
import { evaluatePurchase } from "./purchase_eval.js";

const close = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

// Spec example: 299.575 oz at $41.82 DCA, buy 20 × 1 oz for $1,435 at $63.56 spot
const spent = 41.82 * 299.575;
const r = evaluatePurchase({ spent, oz: 299.575, qty: 20, unitOz: 1, price: 1435, spot: 63.56 });
close(r.dcaNow, 41.82);
close(r.dcaAfter, (spent + 1435) / 319.575);
assert.equal(r.direction, "up");
close(r.premiumUsd, 1435 - 1271.2);
close(r.premiumPerOz, 163.8 / 20);
close(r.premiumPct, 163.8 / 1271.2 * 100);
close(r.dcaNeutralPrice, 836.4);
close(r.shareOfPile, 20 / 319.575);

// Paying exactly the DCA-neutral price leaves DCA flat; below it, DCA goes down
assert.equal(evaluatePurchase({ spent, oz: 299.575, qty: 20, unitOz: 1, price: 836.4 }).direction, "flat");
assert.equal(evaluatePurchase({ spent, oz: 299.575, qty: 20, unitOz: 1, price: 800 }).direction, "down");

// No existing holdings: DCA now null, DCA after = cost/oz, no direction
const first = evaluatePurchase({ spent: null, oz: 0, qty: 1, unitOz: 1, price: 4000, spot: 3900 });
assert.equal(first.dcaNow, null);
close(first.dcaAfter, 4000);
assert.equal(first.direction, null);
assert.equal(first.shareOfPile, 1);

// Missing spot: premium null, DCA still computed
const noSpot = evaluatePurchase({ spent: 100, oz: 4, qty: 1, unitOz: 1, price: 30, spot: null });
assert.equal(noSpot.premiumUsd, null);
close(noSpot.dcaAfter, 26);

// Missing price: DCA after null, never 0; bad qty → everything null
assert.equal(evaluatePurchase({ spent: 100, oz: 4, qty: 1, unitOz: 1, price: "" }).dcaAfter, null);
assert.equal(evaluatePurchase({ spent: 100, oz: 4, qty: 0, unitOz: 1, price: 30 }).ozNew, null);

// Strings from inputs are accepted
close(evaluatePurchase({ spent: 100, oz: 4, qty: "2", unitOz: "0.1808", price: "10" }).ozNew, 0.3616);

console.log("purchase_eval: all assertions passed");
