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


def derive_rows_from_snapshots(metal: str, exclude: set[tuple[str, str]] | None = None) -> list[dict]:
    """Day-over-day movement for days that predate comex_vault_flow, derived from
    the per-vault snapshot tables' own previous-day balances (the spec's
    totals-only fallback). Rows are marked `derived: True` and carry no
    received/withdrawn/adjustment from the source:

      change in total      = real physical ounces (exact, immune to relabeling)
      total flat, reg moved = a pure relabel of |change in registered|
      total moved, reg moved by a different amount = AMBIGUOUS (physical and a
        relabel both possible); physical is still exact, the relabel is unknown (NULL)

    `exclude` = {(report_date, depository)} that already have real line items;
    those are never overridden. Keys are the date the snapshot row was stored
    under (older rows used the server date, so a day can be off by one).
    """
    exclude = exclude or set()
    out = []
    for r in db.get_depository_snapshots_with_prev(metal):
        if (r["date"], r["depository"]) in exclude:
            continue
        t, pt = r["total"], r["prev_total"]
        g, pg = r["registered"], r["prev_registered"]
        if None in (t, pt, g, pg):
            continue
        d_total, d_reg = t - pt, g - pg
        near = lambda x: abs(x) <= RECON_TOLERANCE_OZ
        relabel = None  # signed: negative = registered -> eligible
        if near(d_total):
            movement = "flat" if near(d_reg) else "relabel"
            relabel = 0.0 if near(d_reg) else d_reg
        elif near(d_reg) or near(d_reg - d_total):
            movement = "in" if d_total > 0 else "out"
            relabel = 0.0
        else:
            movement = "mixed"   # ambiguous: physical exact, relabel not recoverable
        out.append({
            "metal": metal, "depository": r["depository"], "report_date": r["date"],
            "activity_date": None, "derived": True,
            "total_received": max(d_total, 0.0), "total_withdrawn": max(-d_total, 0.0),
            "reg_adjustment": relabel, "elig_adjustment": (-relabel if relabel is not None else None),
            "total_net": d_total, "reg_today": g, "elig_today": r["eligible"], "total_today": t,
            "physical_in_oz": max(d_total, 0.0), "physical_out_oz": max(-d_total, 0.0),
            "physical_net_oz": d_total,
            "relabel_oz": abs(relabel) if relabel is not None else None,
            "relabel_direction": None if not relabel else ("reg_to_elig" if relabel < 0 else "elig_to_reg"),
            "movement": movement, "checks": {}, "reconciles": None,
        })
    return out


def _sum(row: dict, *keys):
    vals = [_num(row.get(k)) for k in keys]
    return None if any(v is None for v in vals) else sum(vals)


def classify_rows(rows: list[dict]) -> list[dict]:
    return [classify_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Story #4 — system-level flow (aggregate over depositories, per report date)
# Story #8 — delivery-month pressure (descriptive only; no score, no threshold)
# ---------------------------------------------------------------------------
from . import db  # noqa: E402  (kept below the pure helpers so they import stdlib-free in tests)
from .units import GOLD_CONTRACT_OZ, SILVER_CONTRACT_OZ  # noqa: E402

_CONTRACT_OZ = {"XAG": SILVER_CONTRACT_OZ, "XAU": GOLD_CONTRACT_OZ}


def _nz(v) -> float:
    return v if isinstance(v, (int, float)) else 0.0


def _delivery_rows(metal: str) -> list[dict]:
    # delivery_notices is fetched as type=ytd (see CLAUDE.md, Tab: Inventory)
    return db.get_gold_delivery_history("ytd") if metal == "XAU" else db.get_delivery_history("ytd")


def _aggregate_rows(metal: str) -> list[dict]:
    return db.get_gold_aggregate_history() if metal == "XAU" else db.get_aggregate_history()


def compute_system_flow(metal: str, since: str | None = None) -> dict:
    """COMEX-wide physical flow per report date, plus the delivery-notice series
    on its own dates. The three series are returned separately and never
    merged: each carries its own as-of date, and the display claims no link
    between a notice and a vault withdrawal.

    A vault-day with unknown (NULL) line items contributes nothing to that
    day's sums and is counted in `unknown_vaults` so the day isn't read as
    complete."""
    rows = db.get_vault_flow(metal, since=since)
    real_start = min((r["report_date"] for r in rows), default=None)
    # Days that predate line items: physical movement derived from each vault's
    # own day-over-day totals (exact), flagged derived. The withdrawn side
    # (registered vs eligible) is not recoverable, so it is its own bucket.
    derived = [
        r for r in derive_rows_from_snapshots(metal, {(r["report_date"], r["depository"]) for r in rows})
        if not since or r["report_date"] >= since
    ]
    by_date: dict[str, dict] = {}

    def _day(r):
        return by_date.setdefault(r["report_date"], {
            "report_date": r["report_date"], "activity_date": r.get("activity_date"),
            "received_oz": 0.0, "withdrawn_reg_oz": 0.0, "withdrawn_elig_oz": 0.0,
            "withdrawn_unsplit_oz": 0.0,
            "reg_to_elig_oz": 0.0, "elig_to_reg_oz": 0.0, "unknown_vaults": 0,
            "derived_vaults": 0, "ambiguous_vaults": 0,
        })

    for r in derived:
        d = _day(r)
        d["derived_vaults"] += 1
        d["received_oz"] += r["total_received"]
        d["withdrawn_unsplit_oz"] += r["total_withdrawn"]
        adj = r["reg_adjustment"]
        if adj is None:
            d["ambiguous_vaults"] += 1
        elif adj < 0:
            d["reg_to_elig_oz"] += -adj
        elif adj > 0:
            d["elig_to_reg_oz"] += adj
    for r in rows:
        d = _day(r)
        if r["total_received"] is None or r["total_withdrawn"] is None or r["reg_adjustment"] is None:
            d["unknown_vaults"] += 1
            continue
        d["received_oz"] += _nz(r["total_received"])
        d["withdrawn_reg_oz"] += _nz(r["reg_withdrawn"])
        d["withdrawn_elig_oz"] += _nz(r["elig_withdrawn"])
        adj = r["reg_adjustment"]
        if adj < 0:
            d["reg_to_elig_oz"] += -adj
        elif adj > 0:
            d["elig_to_reg_oz"] += adj
    flow = [by_date[k] for k in sorted(by_date)]
    for i, d in enumerate(flow):
        d["withdrawn_oz"] = d["withdrawn_reg_oz"] + d["withdrawn_elig_oz"] + d["withdrawn_unsplit_oz"]
        d["net_physical_oz"] = d["received_oz"] - d["withdrawn_oz"]
        for n in (5, 20):
            window = flow[max(0, i - n + 1): i + 1]
            # a rolling sum over fewer than n real report dates is not a n-day sum
            d[f"net_physical_{n}d_oz"] = (
                sum(w["net_physical_oz"] for w in window) if len(window) == n else None
            )

    contract_oz = _CONTRACT_OZ[metal]
    notices = [
        {
            "date": n["date"],
            "stopped_contracts": n["daily_stopped"],
            "stopped_oz": n["daily_stopped"] * contract_oz if n["daily_stopped"] is not None else None,
        }
        for n in _delivery_rows(metal)
        if not since or n["date"] >= since
    ]
    return {
        "metal": metal,
        "coverage_start": flow[0]["report_date"] if flow else None,
        "line_items_start": real_start,
        "vault_flow": flow,
        "delivery_stopped": notices,
    }


def _asof(rows: list[dict], date: str):
    """Last row on or before `date` (as-of lookup variant) or None."""
    best = None
    for r in rows:
        if r["date"] <= date:
            best = r
        else:
            break
    return best


def compute_delivery_month_pressure(metal: str, months: int = 4) -> dict:
    """Per calendar month of delivery notices: cumulative ounces stopped vs.
    registered (month start / now) and eligible headroom, plus elig->reg
    conversions where vault-flow coverage exists. Descriptive only.

    'Month' is the calendar month of the notice date — an approximation of the
    delivery month (notices for a month's contract begin at the end of the
    prior month); documented rather than hidden."""
    contract_oz = _CONTRACT_OZ[metal]
    notices = _delivery_rows(metal)
    agg = _aggregate_rows(metal)
    flow = db.get_vault_flow(metal)
    flow_start = min((r["report_date"] for r in flow), default=None)

    conv_by_date: dict[str, float] = {}
    for r in flow:
        if r["reg_adjustment"] is not None and r["reg_adjustment"] > 0:
            conv_by_date[r["report_date"]] = conv_by_date.get(r["report_date"], 0.0) + r["reg_adjustment"]

    month_keys = sorted({n["date"][:7] for n in notices})[-months:]
    out = []
    for mk in month_keys:
        days_n = [n for n in notices if n["date"].startswith(mk) and n["daily_stopped"] is not None]
        month_first = f"{mk}-01"
        start_row = _asof(agg, _prev_day(month_first))
        complete = flow_start is not None and flow_start <= month_first
        days, cum_n, cum_c = [], 0.0, 0.0
        for n in days_n:
            cum_n += n["daily_stopped"] * contract_oz
            cum_c += conv_by_date.get(n["date"], 0.0)
            a = _asof(agg, n["date"])
            days.append({
                "date": n["date"],
                "cumulative_stopped_oz": cum_n,
                "registered_oz": a["registered"] if a else None,
                "eligible_oz": a["eligible"] if a else None,
                "cumulative_elig_to_reg_oz": cum_c if complete else None,
            })
        out.append({
            "month": mk,
            "notice_days": len(days_n),
            "registered_at_month_start_oz": start_row["registered"] if start_row else None,
            "registered_latest_oz": days[-1]["registered_oz"] if days else None,
            "eligible_latest_oz": days[-1]["eligible_oz"] if days else None,
            "cumulative_stopped_oz": cum_n if days else None,
            # NULL, not 0, when vault-flow coverage doesn't reach the month's start
            "elig_to_reg_conversions_oz": cum_c if (days and complete) else None,
            "conversions_coverage_complete": complete,
            "days": days,
        })
    return {"metal": metal, "vault_flow_coverage_start": flow_start, "months": out}


def _prev_day(iso: str) -> str:
    from datetime import date, timedelta
    return str(date.fromisoformat(iso) - timedelta(days=1))
