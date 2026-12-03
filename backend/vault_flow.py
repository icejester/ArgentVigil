"""Stock & Flow: classify COMEX per-vault line items (specs/stock-and-flow-spec.md).

Pure logic over rows persisted in `comex_vault_flow`. Classification is cheap
arithmetic over ~12 rows/day, so it is computed on read (a rule fix never needs
a data migration); the raw line items are what's persisted.

Movement types (spec section 1):
  received / withdrawn   physical ounces in / out of the vault
  adjustment             relabel between registered and eligible; metal stays
Delivery notices are NOT vault events and never appear here.
"""
from __future__ import annotations

# CME rounds to ounces/thousandths; allow a little float slack in reconciliation.
RECON_TOLERANCE_OZ = 1.0


def _num(v):
    return v if isinstance(v, (int, float)) else None


def _close(a, b) -> bool | None:
    """None when either side is missing (can't be checked), else tolerance match."""
    if a is None or b is None:
        return None
    return abs(a - b) <= RECON_TOLERANCE_OZ


def classify_row(row: dict) -> dict:
    """Add derived movement fields + reconciliation checks to one stored row.

    physical_net_oz  = total received - total withdrawn  (real ounces in/out)
    relabel_oz       = |registered adjustment|           (metal that stayed put)
    relabel_direction = 'reg_to_elig' | 'elig_to_reg' | None
    movement         = 'in' | 'out' | 'relabel' | 'mixed' | 'flat' | None
    reconciles       = True / False / None (None = nothing to check, i.e. NULLs)
    """
    out = dict(row)
    t_rec, t_wd = _num(row.get("total_received")), _num(row.get("total_withdrawn"))
    r_adj = _num(row.get("reg_adjustment"))
    e_adj = _num(row.get("elig_adjustment"))

    physical = (t_rec - t_wd) if (t_rec is not None and t_wd is not None) else None
    out["physical_in_oz"] = t_rec
    out["physical_out_oz"] = t_wd
    out["physical_net_oz"] = physical
    out["relabel_oz"] = abs(r_adj) if r_adj is not None else None
    if r_adj is None or r_adj == 0:
        out["relabel_direction"] = None
    else:
        out["relabel_direction"] = "reg_to_elig" if r_adj < 0 else "elig_to_reg"

    moved = physical not in (None, 0)
    relabeled = bool(r_adj) or bool(e_adj)
    if physical is None and r_adj is None:
        out["movement"] = None
    elif moved and relabeled:
        out["movement"] = "mixed"
    elif moved:
        out["movement"] = "in" if physical > 0 else "out"
    elif relabeled:
        out["movement"] = "relabel"
    else:
        out["movement"] = "flat"

    checks = {
        # each side: previous + net + adjustment = today
        "reg_balance": _close(
            _sum(row, "reg_prev", "reg_net", "reg_adjustment"), _num(row.get("reg_today"))),
        "elig_balance": _close(
            _sum(row, "elig_prev", "elig_net", "elig_adjustment"), _num(row.get("elig_today"))),
        "total_balance": _close(
            _sum(row, "total_prev", "total_net", "total_adjustment"), _num(row.get("total_today"))),
        # net = received - withdrawn on each side
        "total_net": _close(physical, _num(row.get("total_net"))),
        # a relabel moves metal between the two sides: adjustments cancel
        "adjustments_cancel": _close(_sum(row, "reg_adjustment", "elig_adjustment"), 0.0)
        if r_adj is not None and e_adj is not None else None,
    }
    out["checks"] = checks
    known = [v for v in checks.values() if v is not None]
    out["reconciles"] = all(known) if known else None
    return out


def _sum(row: dict, *keys):
    vals = [_num(row.get(k)) for k in keys]
    return None if any(v is None for v in vals) else sum(vals)


def classify_rows(rows: list[dict]) -> list[dict]:
    return [classify_row(r) for r in rows]
