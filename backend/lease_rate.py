"""Implied lease rate (specs/stock-and-flow-spec.md Story #6).

    implied_lease ≈ SOFR − annualized futures carry
    annualized carry = (next ÷ front − 1) × (12 ÷ months between the two delivery months)

A derived estimate from AV's front/next curve spread and SOFR — NOT an official
LBMA lease rate, and not a forecast. Computed at read time, never persisted
(derived-values convention). Any missing input leaves that day's result NULL.
"""
from __future__ import annotations

from datetime import date

from . import db

_MONTH_CODES = "FGHJKMNQUVXZ"
# A SOFR print older than this relative to the curve date is not "that day's"
# rate — leave the result NULL rather than carry a stale figure forward.
SOFR_MAX_STALENESS_DAYS = 7

FORMULA = "implied lease ≈ SOFR − annualized carry; carry = (next ÷ front − 1) × 12 ÷ months between delivery months"


def _delivery_ym(symbol: str | None) -> tuple[int, int] | None:
    """'SIH27.CMX' -> (2027, 3); None if the symbol doesn't parse."""
    try:
        return 2000 + int(symbol[3:5]), _MONTH_CODES.index(symbol[2]) + 1
    except (TypeError, ValueError, IndexError):
        return None


def months_between(front: str | None, nxt: str | None) -> int | None:
    a, b = _delivery_ym(front), _delivery_ym(nxt)
    if not a or not b:
        return None
    gap = (b[0] - a[0]) * 12 + (b[1] - a[1])
    return gap if gap > 0 else None


def compute_implied_lease(metal: str, since: str | None = None) -> dict:
    sofr = db.get_fred_observations("SOFR", "1900-01-01")  # sorted by date ascending
    sofr = [r for r in sofr if r.get("value") is not None]
    rows = []
    j, last = 0, None
    for c in db.get_curve_spread_series(metal):
        d = c["date"]
        if since and d < since:
            continue
        while j < len(sofr) and sofr[j]["date"] <= d:   # as-of lookup: on or before
            last = sofr[j]
            j += 1
        gap = months_between(c.get("front_month_symbol"), c.get("next_month_symbol"))
        front, nxt = c.get("front_month_price"), c.get("next_month_price")
        carry = None
        if gap and front and nxt:
            carry = (nxt / front - 1) * (12 / gap) * 100
        sofr_pct, sofr_date = (last["value"], last["date"]) if last else (None, None)
        if sofr_date and (date.fromisoformat(d) - date.fromisoformat(sofr_date)).days > SOFR_MAX_STALENESS_DAYS:
            sofr_pct = None
        rows.append({
            "date": d,
            "front_month_symbol": c.get("front_month_symbol"),
            "next_month_symbol": c.get("next_month_symbol"),
            "months_between": gap,
            "curve_spread_pct": c.get("curve_spread_pct"),
            "carry_annualized_pct": carry,
            "sofr_pct": sofr_pct,
            "sofr_date": sofr_date,
            "implied_lease_pct": (sofr_pct - carry) if (sofr_pct is not None and carry is not None) else None,
        })
    return {"metal": metal, "formula": FORMULA, "rows": rows}
