"""COMEX depository reference + vault dossier (specs/stock-and-flow-spec.md Story #3).

The reference data (operators, facilities, event log) is hand-maintained in
seed_data/comex_depositories.json — CME blocks automated access, so there is no
upstream fetch. Inventory/flow numbers come from the existing per-vault tables.

CME reports inventory per depository COMPANY, never per facility: a multi-site
company has one number and several map pins, and the dossier says so.
"""
from __future__ import annotations

import json
import os
import re

from . import db, vault_flow

SEED_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "seed_data", "comex_depositories.json")

_VARIANT_RE = re.compile(r"\s*-\s*ENHANCED DELIVERY.*$", re.IGNORECASE)


def base_name(depository: str) -> str:
    """'BRINK'S, INC.- ENHANCED DELIVERY (400 OZ AND ELIGIBLE BRANDS)' -> "BRINK'S, INC."."""
    return _VARIANT_RE.sub("", depository).strip()


def variant_of(depository: str) -> str:
    return "enhanced_delivery" if _VARIANT_RE.search(depository) else "standard"


def load_seed(path: str = SEED_PATH) -> dict:
    with open(path) as f:
        return json.load(f)


_CONFIDENCE = {"documented", "reported", "unverified"}


def persist_seed(seed: dict | None = None) -> dict:
    seed = seed or load_seed()
    for e in seed["events"]:
        if e["confidence"] not in _CONFIDENCE:
            raise ValueError(f"comex_depositories.json: bad confidence {e['confidence']!r}")
    db.replace_comex_depository_reference(seed["depositories"], seed["events"])
    return seed


def reference_view() -> dict:
    """Reference rows; self-seeds on first read (frozen environments have no collector)."""
    ref = db.get_comex_depository_reference()
    if not ref["depositories"]:
        persist_seed()
        ref = db.get_comex_depository_reference()
    seed_meta = load_seed()
    ref["reviewed_as_of"] = seed_meta.get("reviewed_as_of")
    ref["note"] = seed_meta.get("note")
    return ref


def _company_totals(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        b = base_name(r["depository"])
        c = out.setdefault(b, {"registered": 0.0, "eligible": 0.0, "total": 0.0})
        for k in c:
            c[k] += r[k] or 0.0
    return out


def dossier(metal: str, depository: str) -> dict | None:
    """Everything the vault dossier page needs for one depository company and
    one metal. None if the depository is unknown to the reference table."""
    ref = reference_view()
    base = base_name(depository)
    dep = next((d for d in ref["depositories"] if d["depository_name"] == base), None)
    if dep is None:
        return None
    facilities = [f for f in ref["facilities"] if f["depository_name"] == base]
    events = [e for e in ref["events"] if e["depository_name"] == base]

    hist_all = db.get_gold_depository_history() if metal == "XAU" else db.get_depository_history()
    hist = [r for r in hist_all if base_name(r["depository"]) == base]
    latest_date = max((r["date"] for r in hist_all), default=None)
    day_rows = [r for r in hist_all if r["date"] == latest_date]
    totals = _company_totals(day_rows)
    comex_total = sum(t["total"] for t in totals.values())
    mine = totals.get(base)
    ranked = sorted(totals.items(), key=lambda kv: kv[1]["total"], reverse=True)
    today = None
    if mine is not None:
        today = {
            "date": latest_date,
            **mine,
            "share_of_comex_total": (mine["total"] / comex_total) if comex_total else None,
            "rank": next((i + 1 for i, (k, _) in enumerate(ranked) if k == base), None),
            "of": len(ranked),
            "variants": [
                {"depository": r["depository"], "variant": variant_of(r["depository"]),
                 "registered": r["registered"], "eligible": r["eligible"], "total": r["total"]}
                for r in day_rows if base_name(r["depository"]) == base
            ],
        }

    real = [r for r in db.get_vault_flow(metal) if base_name(r["depository"]) == base]
    have = {(r["report_date"], r["depository"]) for r in db.get_vault_flow(metal)}
    classified = vault_flow.classify_rows(real)
    # Days before line items existed: derive net movement from the snapshot
    # tables' previous-day balances (flagged derived=True; never overrides real).
    derived = [r for r in vault_flow.derive_rows_from_snapshots(metal, exclude=have)
               if base_name(r["depository"]) == base]
    flow_history = sorted(derived + classified, key=lambda r: (r["report_date"], r["depository"]))
    return {
        "metal": metal,
        "depository": dep,
        "facilities": facilities,
        "multi_facility": len(facilities) > 1,
        "inventory_scope_note": "CME reports inventory per depository company, not per facility."
        + (" This company has more than one approved site, so the pins share one combined figure."
           if len(facilities) > 1 else ""),
        "today": today,
        "stock_history": hist,
        "flow_history": flow_history,
        "events": events,
        "reference_reviewed_as_of": ref.get("reviewed_as_of"),
    }
