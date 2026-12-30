"""Stack Tracker business logic — CRUD, bulk-entry expansion, melt-value
valuation, and photo upload. See specs/stackTracker-spec.md.

Melt value crosses into argentvigil.db read-only, via backend.db's existing
spot-price getter — a Python-level import, not a second raw connection or
an ATTACH DATABASE, per the spec's "a read, not a write" framing."""

import os
import shutil
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, UploadFile

from . import db as main_db
from . import stack_db

METALS = {"silver", "gold", "bimetallic"}
FORMS = {"coin", "bar", "round", "other"}

# Fixed-but-extensible per the spec's Open Question #3 resolution — plain
# text validated against this list (not a SQL CHECK/enum), so adding a new
# grading service later is a one-line change here, never a migration.
GRADING_SERVICES = ["PCGS", "NGC", "ANACS", "Ungraded"]

# Sovereign-coin/casino-token/whatever-it-is series — SUGGESTIONS, not a
# validated allowlist. Powers the quick-pick dropdown ("Canadian Maple
# Leaf (37)" grouping) but series is genuinely freehand text underneath —
# per the user's explicit call ("this DB is mine... why not make the
# series 'Luxor'"), any non-empty string is a valid series, no 400 on an
# unrecognized value. Bars/rounds/generic items simply leave this null.
SERIES = [
    "American Eagle",
    "Canadian Maple Leaf",
    "Austrian Philharmonic",
    "British Britannia",
    "South African Krugerrand",
    "Australian Kangaroo/Kookaburra",
    "Mexican Libertad",
    "Chinese Silver Panda",
    "Ukraine Archangel Michael",
    "Niue",
    "APMEX",
    "US - Constitutional",
    "Other/Generic",
]

# sub_type — a second, optional freehand tier under series (2026-09-20),
# for series that hold more than one distinct design/denomination (e.g.
# "US - Constitutional" spanning Washington Quarter/Kennedy Half/Barber
# Half/Peace Dollar/Morgan Dollar/etc; "Canada - Bullion" spanning Maple
# Leaf/Red-tailed Hawk). Same freehand-suggestions convention as SERIES —
# this is a short starter list, not a validated enum; the group-by view's
# real known-values list is drawn from distinct sub_type values already in
# the data, same as SeriesInput already does for series. A series with no
# real sub_type variation (Krugerrand, generic bars) simply leaves every
# item's sub_type null — the group-by view skips the nesting level
# entirely in that case, per the design discussion.
SUB_TYPES = [
    "Washington Quarter",
    "Standing Liberty Quarter",
    "Barber Quarter",
    "Barber Half",
    "Kennedy Half",
    "Franklin Half",
    "Roosevelt Dime",
    "Mercury Dime",
    "Peace Dollar",
    "Morgan Dollar",
    "Maple Leaf",
    "Red-tailed Hawk",
    "Kookaburra",
    "Kangaroo",
    "Crocodile",
]

# Group-update: fields that are usually genuinely IDENTICAL across a
# same-purchase lot (what the item IS/says), as opposed to
# purchase_date/count, which are usually per-row-different even within one
# order — see bulk_update_items. purchase_price is included since the user
# wants to correct a whole lot's price at once (e.g. "these were actually
# $X each, not what I originally entered"), not because it's usually
# identical across a lot the way series/notes/mint_year are.
BULK_UPDATE_FIELDS = [
    "description", "metal", "form", "silver_weight_oz", "gold_weight_oz",
    "unit_weight_oz", "purchase_date", "purchase_price", "premium_paid",
    "mint_year", "series", "sub_type", "mint_mark", "mintage",
    "grading_service", "grade", "certification_number", "numismatic_value",
    "numismatic_value_as_of", "numismatic_notes",
]

MAX_PHOTOS_PER_ITEM = 5
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10MB

_ITEM_COLUMNS = [
    "description", "metal", "form", "silver_weight_oz", "gold_weight_oz",
    "unit_weight_oz", "count", "lot_id", "purchase_date", "purchase_price", "premium_paid",
    "mint_year", "series", "sub_type", "mint_mark", "mintage",
    "grading_service", "grade", "certification_number", "numismatic_value",
    "numismatic_value_as_of", "numismatic_notes",
]

# Quick-pick unit weights (oz per single unit) for the simplified tracker's
# common cases — 1oz/10oz bullion, and the standard 90%-silver junk-silver
# quarter (0.1808 troy oz of actual silver content per coin). Frontend
# offers these plus a free-entry custom field; not enforced server-side
# (unit_weight_oz is a plain REAL, any positive value is valid) since real
# holdings include denominations outside this short list (dimes, halves,
# other bar sizes).
UNIT_WEIGHT_QUICK_PICKS = {
    "1 oz": 1.0,
    "10 oz": 10.0,
    "90% silver quarter": 0.1808,
}


def _validate_item_fields(fields: dict):
    metal = fields.get("metal")
    if metal not in METALS:
        raise HTTPException(400, f"metal must be one of {sorted(METALS)}")
    form = fields.get("form")
    if form not in FORMS:
        raise HTTPException(400, f"form must be one of {sorted(FORMS)}")
    grading_service = fields.get("grading_service")
    if grading_service and grading_service not in GRADING_SERVICES:
        raise HTTPException(400, f"grading_service must be one of {GRADING_SERVICES} or empty")
    # series: deliberately unvalidated — freehand text, see SERIES's docstring.
    if not fields.get("description"):
        raise HTTPException(400, "description is required")


def create_item(fields: dict) -> int:
    """Plain single-item create — count is a genuine multiplier,
    purchase_price is total-for-this-row's count. lot_id stays NULL."""
    _validate_item_fields(fields)
    _spot_updates(fields, "captured")  # reject a bad spot before inserting
    row = {col: fields.get(col) for col in _ITEM_COLUMNS}
    row["count"] = row.get("count") or 1
    row["lot_id"] = None
    with stack_db.get_conn() as conn:
        cur = conn.execute(
            f"""INSERT INTO stack_items ({", ".join(_ITEM_COLUMNS)})
                VALUES ({", ".join(":" + c for c in _ITEM_COLUMNS)})""",
            row,
        )
        new_id = cur.lastrowid
    set_item_spots([new_id], fields, default_source="captured")
    return new_id


def create_bulk(fields: dict) -> list[int]:
    """Bulk-entry path: quantity separate rows, each count=1, each
    purchase_price=unit_price, all sharing one generated lot_id. Distinct
    from create_item's count-as-multiplier semantics — see spec's Bulk
    entry note. Never mutates the caller's dict (lot_id/count/purchase_price
    are overridden per generated row, the rest is shared)."""
    quantity = fields.get("quantity")
    if not quantity or quantity < 1:
        raise HTTPException(400, "quantity must be a positive integer")
    unit_price = fields.get("unit_price")

    shared = {col: fields.get(col) for col in _ITEM_COLUMNS}
    _validate_item_fields(shared)
    _spot_updates(fields, "captured")  # reject a bad spot before inserting
    lot_id = uuid.uuid4().hex

    ids = []
    with stack_db.get_conn() as conn:
        for _ in range(int(quantity)):
            row = dict(shared)
            row["count"] = 1
            row["lot_id"] = lot_id
            row["purchase_price"] = unit_price
            cur = conn.execute(
                f"""INSERT INTO stack_items ({", ".join(_ITEM_COLUMNS)})
                    VALUES ({", ".join(":" + c for c in _ITEM_COLUMNS)})""",
                row,
            )
            ids.append(cur.lastrowid)
    set_item_spots(ids, fields, default_source="captured")
    return ids


def update_item(item_id: int, fields: dict):
    if get_item(item_id) is None:
        raise HTTPException(404, f"No stack item with id {item_id}")
    _validate_item_fields(fields)
    row = {col: fields.get(col) for col in _ITEM_COLUMNS}
    row["count"] = row.get("count") or 1
    row["id"] = item_id
    with stack_db.get_conn() as conn:
        conn.execute(
            f"""UPDATE stack_items SET {", ".join(f"{c} = :{c}" for c in _ITEM_COLUMNS)},
                updated_at = datetime('now')
                WHERE id = :id""",
            row,
        )


def bulk_update_items(item_ids: list[int], fields: dict) -> int:
    """Applies a subset of fields (BULK_UPDATE_FIELDS — every stack_items
    column except count and lot_id) to every row in item_ids, e.g. "these
    12 rows from the 1/29 order are all 2013 Canadian Maple Leafs, PCGS
    MS70" or "I mis-typed this whole order's date, fix all 12 rows at
    once." Deliberately excludes count — per the user's own framing,
    quantity-per-row is inherent to how the rows were created (single vs.
    bulk-entry) and isn't a "what these items share" fact the way
    date/price/series/grading/etc. are. Also excludes lot_id, which is
    system-managed (assigned by create_bulk, never user-editable).

    Only keys actually present with a non-None value in `fields` are
    applied — an omitted/None field is left untouched on every target row,
    not blanked out. This is a real semantic difference from update_item
    (whose PUT is a full replace) and is why this doesn't just loop
    update_item per id."""
    unknown = set(fields) - set(BULK_UPDATE_FIELDS)
    if unknown:
        raise HTTPException(400, f"bulk update only supports fields {BULK_UPDATE_FIELDS}, got unknown: {sorted(unknown)}")
    to_apply = {k: v for k, v in fields.items() if v is not None and v != ""}
    if not to_apply:
        raise HTTPException(400, "no fields to apply — every field was empty/omitted")
    if not item_ids:
        raise HTTPException(400, "item_ids must be non-empty")

    # metal/form/grading_service carry the same validation as
    # create_item/update_item (_validate_item_fields) — now that bulk
    # update can touch them, a bad value shouldn't be able to silently
    # corrupt every selected row the way an unvalidated field would.
    if "metal" in to_apply and to_apply["metal"] not in METALS:
        raise HTTPException(400, f"metal must be one of {sorted(METALS)}")
    if "form" in to_apply and to_apply["form"] not in FORMS:
        raise HTTPException(400, f"form must be one of {sorted(FORMS)}")
    if "grading_service" in to_apply and to_apply["grading_service"] not in GRADING_SERVICES:
        raise HTTPException(400, f"grading_service must be one of {GRADING_SERVICES} or empty")

    missing = [i for i in item_ids if get_item(i) is None]
    if missing:
        raise HTTPException(404, f"No stack item(s) with id(s) {missing}")

    set_clause = ", ".join(f"{k} = :{k}" for k in to_apply)
    params = dict(to_apply)
    with stack_db.get_conn() as conn:
        for item_id in item_ids:
            params["id"] = item_id
            conn.execute(
                f"UPDATE stack_items SET {set_clause}, updated_at = datetime('now') WHERE id = :id",
                params,
            )
    return len(item_ids)


def get_item(item_id: int) -> dict | None:
    with stack_db.get_conn() as conn:
        row = conn.execute("SELECT * FROM stack_items WHERE id = ?", (item_id,)).fetchone()
        return dict(row) if row else None


def list_items() -> list[dict]:
    # thumbnail_path is the earliest-added photo's file_path (same ordering
    # list_images() already uses), so the list view can render a real
    # <img src="/stack_images/{thumbnail_path}"> per row with zero extra
    # fetches, rather than just a camera-icon count. photo_count stays too
    # (rows with >1 photo show a "+N" badge alongside the thumbnail).
    with stack_db.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT stack_items.*, COUNT(stack_item_images.id) AS photo_count
            FROM stack_items
            LEFT JOIN stack_item_images ON stack_item_images.stack_item_id = stack_items.id
            GROUP BY stack_items.id
            ORDER BY stack_items.created_at DESC
            """
        ).fetchall()
        items = [dict(r) for r in rows]
        # added_at has only second resolution, so a tight burst of uploads
        # (bulk apply-photo, a fast multi-file select) can tie on it — break
        # ties by id (real insertion order) so "earliest added" is
        # deterministic rather than whichever row SQLite's MIN() happens
        # to pick.
        thumb_by_item = dict(
            conn.execute(
                """
                SELECT stack_item_id, file_path FROM stack_item_images
                WHERE id IN (
                    SELECT MIN(id) FROM stack_item_images
                    WHERE (stack_item_id, added_at) IN (
                        SELECT stack_item_id, MIN(added_at) FROM stack_item_images GROUP BY stack_item_id
                    )
                    GROUP BY stack_item_id
                )
                """
            ).fetchall()
        )
    for item in items:
        item["thumbnail_path"] = thumb_by_item.get(item["id"])
    return items


# --- Purchase-date spots (specs/stack-lens-spec.md Story #1) ---------------

SPOT_SOURCES = ("captured", "daily_close", "manual")
_SPOT_METALS = ("gold", "silver")
_DAILY_CLOSE_INSTRUMENT = {"gold": "XAU_YAHOO_DAILY_CLOSE", "silver": "XAG_YAHOO_DAILY_CLOSE"}


def _spot_updates(fields: dict, default_source: str) -> dict:
    """Validate and shape the spot columns to write (see set_item_spots).
    Split out so create paths can reject a bad value BEFORE inserting a row.

    A metal is touched only if its `{metal}_spot_at_purchase` key is present
    in `fields`; a present None clears that metal's value, source and price
    date together (nulls-over-zeros: never a 0, never a half-set trio).
    Source defaults to `default_source`; price_date defaults to today for
    'captured' and stays NULL otherwise unless the caller supplies it."""
    sets: dict[str, object] = {}
    for metal in _SPOT_METALS:
        key = f"{metal}_spot_at_purchase"
        if key not in fields:
            continue
        value = fields[key]
        if value is None or value == "":
            sets[key] = sets[f"{metal}_spot_source"] = sets[f"{metal}_spot_price_date"] = None
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{key} must be a number")
        if value <= 0:
            raise HTTPException(400, f"{key} must be positive")
        source = fields.get(f"{metal}_spot_source") or default_source
        if source not in SPOT_SOURCES:
            raise HTTPException(400, f"{metal}_spot_source must be one of {SPOT_SOURCES}")
        price_date = fields.get(f"{metal}_spot_price_date")
        if price_date is None and source == "captured":
            price_date = datetime.now(timezone.utc).date().isoformat()
        sets[key] = value
        sets[f"{metal}_spot_source"] = source
        sets[f"{metal}_spot_price_date"] = price_date
    return sets


def set_item_spots(item_ids: list[int], fields: dict, default_source: str = "manual") -> int:
    """Write frozen purchase-date spot(s) for the given rows. This and the
    backfill are the only writers; neither goes through update_item's
    full-replace, so an ordinary edit can't blank them."""
    sets = _spot_updates(fields, default_source)
    if not sets or not item_ids:
        return 0
    assignments = ", ".join(f"{c} = ?" for c in sets)
    with stack_db.get_conn() as conn:
        cur = conn.executemany(
            f"UPDATE stack_items SET {assignments}, updated_at = datetime('now') WHERE id = ?",
            [(*sets.values(), i) for i in item_ids],
        )
        return cur.rowcount


def backfill_purchase_spots(dry_run: bool = False) -> dict:
    """One-time backfill from AV's real daily closes (settlement_price's
    XAG/XAU_YAHOO_DAILY_CLOSE). Only ever fills a metal whose
    spot_at_purchase is NULL — a 'captured' or 'manual' value (or an
    earlier backfill) is never touched. Uses the most recent close on or
    before purchase_date (weekends/holidays) and stores the date actually
    used. No close on or before the date, or no purchase_date at all,
    leaves the metal blank for manual entry. `dry_run` reports what would
    change without writing."""
    import bisect

    series = {}
    for metal, instrument in _DAILY_CLOSE_INSTRUMENT.items():
        rows = [r for r in main_db.get_settlement_price_series(instrument) if r.get("price") is not None]
        series[metal] = ([r["date"] for r in rows], {r["date"]: r["price"] for r in rows})

    summary = {"filled": 0, "already_set": 0, "no_purchase_date": 0, "no_close_available": 0, "items_updated": 0}
    writes: list[tuple[int, dict]] = []
    for item in list_items():
        if not item.get("purchase_date"):
            summary["no_purchase_date"] += 1
            continue
        patch: dict = {}
        for metal in _SPOT_METALS:
            if item.get(f"{metal}_spot_at_purchase") is not None:
                summary["already_set"] += 1
                continue
            dates, closes = series[metal]
            idx = bisect.bisect_right(dates, item["purchase_date"])
            if not idx:
                summary["no_close_available"] += 1
                continue
            used = dates[idx - 1]
            patch[f"{metal}_spot_at_purchase"] = closes[used]
            patch[f"{metal}_spot_source"] = "daily_close"
            patch[f"{metal}_spot_price_date"] = used
            summary["filled"] += 1
        if patch:
            writes.append((item["id"], patch))
    summary["items_updated"] = len(writes)
    if not dry_run:
        for item_id, patch in writes:
            set_item_spots([item_id], patch, default_source="daily_close")
    summary["dry_run"] = dry_run
    return summary


def delete_item(item_id: int):
    if get_item(item_id) is None:
        raise HTTPException(404, f"No stack item with id {item_id}")
    for image in list_images(item_id):
        _delete_image_file(image["file_path"])
    with stack_db.get_conn() as conn:
        conn.execute("DELETE FROM stack_item_images WHERE stack_item_id = ?", (item_id,))
        conn.execute("DELETE FROM stack_reference_links WHERE stack_item_id = ?", (item_id,))
        conn.execute("DELETE FROM stack_items WHERE id = ?", (item_id,))


# --- Valuation (computed at read time, never persisted) --------------------


def _spot_prices() -> dict:
    """{'silver': price|None, 'gold': price|None} — read-only cross-read
    into argentvigil.db via backend.db's existing getter."""
    latest = main_db.get_latest_spot_prices()
    return {
        "silver": latest.get("XAG", {}).get("price"),
        "gold": latest.get("XAU", {}).get("price"),
    }


def _total_weight_oz(item: dict) -> tuple[float | None, float | None]:
    """(silver_oz, gold_oz) total for this item's full count. Primary path
    (simplified tracker): unit_weight_oz x count, routed to whichever
    metal `metal` names. Dormant richer path, still honored if directly
    set: explicit silver_weight_oz/gold_weight_oz (per-unit, same x count
    scaling) — kept for the per-item-weight/bimetallic case if it's used
    again later, per-item wins over unit_weight_oz if both are somehow set."""
    count = item.get("count") or 1
    silver_oz = item.get("silver_weight_oz")
    gold_oz = item.get("gold_weight_oz")
    if silver_oz is None and gold_oz is None and item.get("unit_weight_oz"):
        total = item["unit_weight_oz"] * count
        if item.get("metal") == "silver":
            return total, None
        if item.get("metal") == "gold":
            return None, total
        return None, None  # bimetallic with only unit_weight_oz has no metal split to assign
    silver_total = silver_oz * count if silver_oz else None
    gold_total = gold_oz * count if gold_oz else None
    return silver_total, gold_total


def compute_valuation(item: dict, spot: dict | None = None) -> dict:
    """melt_value, numismatic_premium, unrealized_gain($/%) for one item.
    Nulls over zeros throughout — a missing spot leg or missing
    numismatic_value never gets silently treated as 0."""
    if spot is None:
        spot = _spot_prices()

    silver_total_oz, gold_total_oz = _total_weight_oz(item)

    silver_leg = silver_total_oz * spot["silver"] if silver_total_oz and spot["silver"] is not None else None
    gold_leg = gold_total_oz * spot["gold"] if gold_total_oz and spot["gold"] is not None else None

    if silver_leg is None and gold_leg is None:
        melt_value = None
    else:
        melt_value = (silver_leg or 0) + (gold_leg or 0)

    numismatic_value = item.get("numismatic_value")
    numismatic_premium = (
        numismatic_value - melt_value if numismatic_value is not None and melt_value is not None else None
    )

    purchase_price = item.get("purchase_price")
    unrealized_gain = None
    unrealized_gain_pct = None
    if purchase_price is not None and melt_value is not None:
        current_value = melt_value + (numismatic_value or 0)
        unrealized_gain = current_value - purchase_price
        if purchase_price:
            unrealized_gain_pct = (unrealized_gain / purchase_price) * 100

    total_weight_oz = None
    if silver_total_oz is not None or gold_total_oz is not None:
        total_weight_oz = (silver_total_oz or 0) + (gold_total_oz or 0)

    return {
        "total_weight_oz": total_weight_oz,
        "melt_value": melt_value,
        "numismatic_premium": numismatic_premium,
        "unrealized_gain": unrealized_gain,
        "unrealized_gain_pct": unrealized_gain_pct,
        **calc_premium_paid(item, silver_total_oz, gold_total_oz),
    }


def calc_premium_paid(item: dict, silver_total_oz=None, gold_total_oz=None) -> dict:
    """Premium paid over melt at purchase (purchase-evaluator-spec.md Story
    #2): purchase_price − Σ(fine oz × that metal's frozen spot_at_purchase).
    Computed at read time, never stored — the hand-entered `premium_paid`
    column is dormant and not read by the UI. NULL if the price or any
    needed frozen spot is missing (never a partial melt). `approx` is True
    when a spot used came from a daily close rather than the moment of
    purchase."""
    if silver_total_oz is None and gold_total_oz is None:
        silver_total_oz, gold_total_oz = _total_weight_oz(item)
    none = {"calc_premium_paid": None, "calc_premium_pct": None, "calc_premium_approx": False}
    price = item.get("purchase_price")
    if price is None or not (silver_total_oz or gold_total_oz):
        return none
    melt_then = 0.0
    approx = False
    for metal, oz in (("silver", silver_total_oz), ("gold", gold_total_oz)):
        if not oz:
            continue
        spot_then = item.get(f"{metal}_spot_at_purchase")
        if spot_then is None:
            return none
        melt_then += oz * spot_then
        approx = approx or item.get(f"{metal}_spot_source") == "daily_close"
    premium = price - melt_then
    return {
        "calc_premium_paid": premium,
        "calc_premium_pct": premium / melt_then * 100 if melt_then else None,
        "calc_premium_approx": approx,
    }


def list_items_with_valuation() -> list[dict]:
    spot = _spot_prices()
    items = list_items()
    for item in items:
        item.update(compute_valuation(item, spot))
    return items


# --- Stack Lens (specs/stack-lens-spec.md Stories #2-#4) --------------------
# Everything here is computed on read; only the frozen purchase-date spots
# (above) are stored. Paid uses purchase-date prices, Melt uses current
# prices (Rule A); each piece is converted, then summed (Rule B); a missing
# input is None, never 0 (Rule C).

LENSES = ("usd", "gold", "silver")


def _pct_rounded(change: float | None) -> float | None:
    return None if change is None else round(change * 100, 1)


def _color_for(change: float | None, own_metal: bool, has_paid: bool) -> str | None:
    """Melt color per Story #4. Own-metal wins first; then no Paid; then a
    change that rounds to 0.0%; else the sign. Decided from the ROUNDED
    percent so the color never disagrees with the printed sign."""
    if own_metal or not has_paid:
        return None
    pct = _pct_rounded(change)
    if pct is None or pct == 0:
        return None
    return "positive" if pct > 0 else "negative"


def compute_lens(pieces: list[dict], spot: dict) -> dict:
    """Pure: `pieces` are dicts with metal ('silver'|'gold'), fine_oz,
    paid_usd and {gold,silver}_spot_at_purchase; `spot` is
    {'gold': x|None, 'silver': y|None}. Returns all three lenses at once so
    the toggle needs no refetch."""
    now = {"usd": 1.0, "gold": spot.get("gold"), "silver": spot.get("silver")}
    gsr = (spot["gold"] / spot["silver"]) if spot.get("gold") and spot.get("silver") else None
    out = {"gsr": gsr, "spot": {"gold": spot.get("gold"), "silver": spot.get("silver")}, "lenses": {}}

    for lens in LENSES:
        rows, melt_total = [], 0.0
        melt_missing = False
        for p in pieces:
            own = lens == p["metal"]
            spot_metal_now = spot.get(p["metal"])
            melt_usd = p["fine_oz"] * spot_metal_now if p.get("fine_oz") is not None and spot_metal_now else None
            div_now = now[lens]
            melt = melt_usd / div_now if melt_usd is not None and div_now else None

            paid_usd = p.get("paid_usd")
            div_then = 1.0 if lens == "usd" else p.get(f"{lens}_spot_at_purchase")
            paid = paid_usd / div_then if paid_usd is not None and div_then else None

            change = melt / paid - 1 if melt is not None and paid else None
            # Price paid is ALWAYS shown in cash, with the purchase-date GSR
            # beside it (user request, 2026-12-24): `paid` above is the
            # lens-denominated figure that Change is computed from; `paid_usd`
            # + `gsr_at_purchase` are what the Paid column displays.
            g_then, s_then = p.get("gold_spot_at_purchase"), p.get("silver_spot_at_purchase")
            gsr_then = g_then / s_then if g_then and s_then else None
            rows.append({
                "id": p["id"], "paid": paid, "melt": melt, "change_pct": _pct_rounded(change),
                "paid_usd": paid_usd, "gsr_at_purchase": gsr_then,
                "gsr_approx": gsr_then is not None and "daily_close" in (p.get("gold_spot_source"), p.get("silver_spot_source")),
                "melt_color": _color_for(change, own, paid is not None),
                "approx": lens != "usd" and p.get(f"{lens}_spot_source") == "daily_close",
            })
            if melt is None:
                melt_missing = True
            else:
                melt_total += melt

        # Story #3: Change compares Paid with the melt of THOSE SAME pieces.
        with_paid = [(p, r) for p, r in zip(pieces, rows) if r["paid"] is not None and r["melt"] is not None]
        paid_total = sum(r["paid"] for _, r in with_paid) if with_paid else None
        matched_melt = sum(r["melt"] for _, r in with_paid) if with_paid else None
        total_change = matched_melt / paid_total - 1 if paid_total else None
        all_own = bool(with_paid) and all(p["metal"] == lens for p, _ in with_paid)
        usd_paid = [p["paid_usd"] for p in pieces if p.get("paid_usd") is not None]
        out["lenses"][lens] = {
            "rows": rows,
            "total": {
                "paid_usd": sum(usd_paid) if usd_paid else None,
                "pieces_with_paid_usd": len(usd_paid),
                "melt": None if (melt_missing or not rows) else melt_total,
                "paid": paid_total,
                "change_pct": _pct_rounded(total_change),
                "melt_color": _color_for(total_change, all_own, paid_total is not None),
                "pieces_with_paid": len(with_paid),
                "pieces_total": len(pieces),
            },
        }
    return out


def lens_view(ids: set[int] | None = None) -> dict:
    """Real stack -> compute_lens. Bimetallic rows (no single metal) and rows
    with no resolvable weight are left out of the lenses and reported. `ids`
    (optional) restricts to those rows so the Stack tab's filters carry
    through: totals must come from the pieces actually shown (Rule B)."""
    spot = _spot_prices()
    pieces, excluded = [], {"bimetallic": 0, "no_weight": 0}
    for item in list_items():
        if ids is not None and item["id"] not in ids:
            continue
        if item["metal"] not in ("silver", "gold"):
            excluded["bimetallic"] += 1
            continue
        silver_oz, gold_oz = _total_weight_oz(item)
        fine_oz = silver_oz if item["metal"] == "silver" else gold_oz
        if not fine_oz:
            excluded["no_weight"] += 1
            continue
        pieces.append({
            "id": item["id"], "description": item["description"], "metal": item["metal"],
            "form": item["form"], "purchase_date": item["purchase_date"], "fine_oz": fine_oz,
            "paid_usd": item["purchase_price"],
            "gold_spot_at_purchase": item["gold_spot_at_purchase"],
            "silver_spot_at_purchase": item["silver_spot_at_purchase"],
            "gold_spot_source": item["gold_spot_source"],
            "silver_spot_source": item["silver_spot_source"],
        })
    result = compute_lens(pieces, spot)
    result["pieces"] = [{k: p[k] for k in ("id", "description", "metal", "form", "purchase_date", "fine_oz")} for p in pieces]
    result["excluded"] = excluded
    return result


def _summarize_group(group_items: list[dict]) -> dict:
    """Shared per-group rollup for both series_summary and date_summary —
    item_count/total_count/oz/melt/spent, everything nulls-over-zeros per
    the standing convention (a group with no real melt_value anywhere in
    it reports None, not a fabricated 0)."""
    total_count = sum(i.get("count") or 1 for i in group_items)
    total_oz = None
    any_oz = False
    total_melt = None
    any_melt = False
    total_spent = None
    any_spent = False
    for i in group_items:
        if i.get("total_weight_oz") is not None:
            total_oz = (total_oz or 0) + i["total_weight_oz"]
            any_oz = True
        if i["melt_value"] is not None:
            total_melt = (total_melt or 0) + i["melt_value"]
            any_melt = True
        if i.get("purchase_price") is not None:
            total_spent = (total_spent or 0) + i["purchase_price"]
            any_spent = True
    return {
        "item_count": len(group_items),
        "total_count": total_count,
        "total_weight_oz": total_oz if any_oz else None,
        "total_melt_value": total_melt if any_melt else None,
        "total_spent": total_spent if any_spent else None,
        "item_ids": [i["id"] for i in group_items],
    }


def series_summary() -> list[dict]:
    """Groups items by `series` for the list view's "grouped by series"
    toggle — e.g. "Canadian Maple Leaf (37)". Items with no series set
    (bars, generic rounds, anything not a recognized sovereign coin series)
    are grouped by `description` instead, so the grouped view stays usable
    for non-series holdings rather than dumping them all into one
    "ungrouped" bucket that hides real distinctions between them."""
    spot = _spot_prices()
    items = list_items()
    groups: dict[tuple[str, str | None], list[dict]] = {}
    for item in items:
        item.update(compute_valuation(item, spot))
        key = (item.get("series") or item["description"], item.get("series"))
        groups.setdefault(key, []).append(item)

    summaries = []
    for (label, series), group_items in groups.items():
        summaries.append({"label": label, "series": series, **_summarize_group(group_items)})
    summaries.sort(key=lambda g: g["label"])
    return summaries


def date_summary() -> list[dict]:
    """Groups items by `purchase_date` — the default list view per the
    user's request ("I only want to see the aggregate when I first open
    the tab"). Items with no purchase_date are grouped under a single
    "Unknown date" bucket rather than one bucket per None, so they're
    still visible instead of silently missing from every group. Sorted
    newest-first (most recent purchase date), matching list_items'
    existing created_at DESC convention."""
    spot = _spot_prices()
    items = list_items()
    groups: dict[str, list[dict]] = {}
    for item in items:
        item.update(compute_valuation(item, spot))
        key = item.get("purchase_date") or "Unknown date"
        groups.setdefault(key, []).append(item)

    summaries = [
        {"label": date, "purchase_date": date if date != "Unknown date" else None, **_summarize_group(group_items)}
        for date, group_items in groups.items()
    ]
    summaries.sort(key=lambda g: g["label"], reverse=True)
    return summaries


def timeseries() -> list[dict]:
    """Cumulative spend vs. cumulative melt value, one row per real
    purchase_date, chronological. Powers the "cost basis vs. current
    value over time" line chart — cumulative_melt_value applies TODAY's
    live spot to each date's running oz total (not a historical spot
    price AV doesn't track for this purpose), so the chart answers "what
    would everything bought up through this date be worth right now,"
    not "what was it worth on that day." Items with no purchase_date are
    excluded entirely (not bucketed, unlike date_summary) — there's no
    real position on a time axis for an unknown date.
    """
    spot = _spot_prices()
    items = [i for i in list_items() if i.get("purchase_date")]
    by_date: dict[str, list[dict]] = {}
    for item in items:
        by_date.setdefault(item["purchase_date"], []).append(item)

    cumulative_spend = 0.0
    cumulative_silver_oz = 0.0
    cumulative_gold_oz = 0.0
    rows = []
    for date in sorted(by_date):
        day_items = by_date[date]
        day_spend = sum(i["purchase_price"] for i in day_items if i.get("purchase_price") is not None)
        cumulative_spend += day_spend
        for item in day_items:
            silver_oz, gold_oz = _total_weight_oz(item)
            cumulative_silver_oz += silver_oz or 0
            cumulative_gold_oz += gold_oz or 0

        cumulative_melt_value = None
        if spot["silver"] is not None or spot["gold"] is not None:
            cumulative_melt_value = (
                cumulative_silver_oz * (spot["silver"] or 0) + cumulative_gold_oz * (spot["gold"] or 0)
            )

        rows.append({
            "date": date,
            "day_spend": day_spend,
            "cumulative_spend": cumulative_spend,
            "cumulative_silver_oz": cumulative_silver_oz,
            "cumulative_gold_oz": cumulative_gold_oz,
            "cumulative_melt_value": cumulative_melt_value,
        })
    return rows


def _series_key(item: dict) -> str:
    """Same grouping key stack.series_summary uses — the series name, or
    the description for un-seriesed items."""
    return item.get("series") or item.get("description") or ""


def value_history(
    series: list[str] | None = None,
    metal: str | None = None,
    form: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict]:
    """Real weekly melt value vs. cost basis, from the earliest purchase
    through today — unlike timeseries(), this uses REAL historical daily
    closes (settlement_price's XAG/XAU_YAHOO_DAILY_CLOSE, back to 2006),
    not today's spot applied backward. Powers the Stack tab's Cost-basis
    chart ("plot value as of several dates since purchase", user request
    2026-09).

    One point per calendar week from the first relevant purchase date to
    today. At each week: the oz held as of that week (items purchased
    on-or-before it) x that week's real silver/gold close = real melt
    value that week; cumulative spend as of that week is the cost-basis
    line. `melt_value`/`gain` are NULL on any week a needed metal's close
    is missing (nulls-over-zeros) — no forward-fill, no today's-spot
    fallback.

    `series` (optional) is a list of series-keys (series name, or
    description for un-seriesed items) to scope to — the multi-select
    legend on the Stack Charts pane passes whatever's currently toggled
    on. Omitted or empty = every series.
    `metal` (optional, "silver"|"gold") mirrors the tab's All/Silver/Gold
    dropdown — restricts to items of that metal so the chart reacts to
    that toggle too. Omitted = both.
    `form` (optional, one of FORMS) mirrors the tab's Form filter
    (coin/bar/round/other) the same way `metal` does. Omitted = every form.
    `date_from`/`date_to` (optional, ISO date strings) restrict to items
    whose own `purchase_date` falls in that range (inclusive) — the tab's
    Date filter. Note this scopes WHICH ITEMS count, not which weeks of
    history are returned: a narrower purchase-date range still produces
    real weekly history from that narrower set's own earliest purchase
    through today, same "real weekly history for whatever's in scope"
    behavior series/metal/form already have.
    """
    from datetime import date as _date, timedelta

    items = [i for i in list_items() if i.get("purchase_date")]
    if series:
        wanted = set(series)
        items = [i for i in items if _series_key(i) in wanted]
    if metal in ("silver", "gold"):
        items = [i for i in items if i.get("metal") == metal]
    if form in FORMS:
        items = [i for i in items if i.get("form") == form]
    if date_from:
        items = [i for i in items if i["purchase_date"] >= date_from]
    if date_to:
        items = [i for i in items if i["purchase_date"] <= date_to]
    if not items:
        return []

    # Real historical daily closes, as {date_str: price}.
    silver_closes = {
        r["date"]: r["price"]
        for r in main_db.get_settlement_price_series("XAG_YAHOO_DAILY_CLOSE")
        if r["price"] is not None
    }
    gold_closes = {
        r["date"]: r["price"]
        for r in main_db.get_settlement_price_series("XAU_YAHOO_DAILY_CLOSE")
        if r["price"] is not None
    }
    silver_dates = sorted(silver_closes)
    gold_dates = sorted(gold_closes)

    def _close_asof(sorted_dates: list[str], closes: dict[str, float], target: str) -> float | None:
        """Most recent real close on-or-before `target` — the "As-of
        lookup" nearest-date variant. Returns None if `target` predates
        all real data."""
        import bisect
        idx = bisect.bisect_right(sorted_dates, target)
        if idx == 0:
            return None
        return closes[sorted_dates[idx - 1]]

    # Purchases bucketed by date, plus a running oz/spend accumulator.
    by_date: dict[str, list[dict]] = {}
    for item in items:
        by_date.setdefault(item["purchase_date"], []).append(item)

    first_purchase = min(by_date)
    today = _date.today()
    start = _date.fromisoformat(first_purchase)
    # Anchor the weekly grid on the first purchase date itself, then step
    # 7 days at a time; always include today as the final point.
    weeks: list[str] = []
    cur = start
    while cur < today:
        weeks.append(cur.isoformat())
        cur += timedelta(days=7)
    if not weeks or weeks[-1] != today.isoformat():
        weeks.append(today.isoformat())

    sorted_purchase_dates = sorted(by_date)
    rows: list[dict] = []
    for week in weeks:
        cum_silver_oz = 0.0
        cum_gold_oz = 0.0
        cum_spend = 0.0
        for pdate in sorted_purchase_dates:
            if pdate > week:
                break
            for it in by_date[pdate]:
                s_oz, g_oz = _total_weight_oz(it)
                cum_silver_oz += s_oz or 0
                cum_gold_oz += g_oz or 0
                if it.get("purchase_price") is not None:
                    cum_spend += it["purchase_price"]

        s_close = _close_asof(silver_dates, silver_closes, week) if cum_silver_oz else 0.0
        g_close = _close_asof(gold_dates, gold_closes, week) if cum_gold_oz else 0.0
        # NULL melt if a metal we actually hold has no real close as-of this week.
        missing = (cum_silver_oz and s_close is None) or (cum_gold_oz and g_close is None)
        melt = None if missing else cum_silver_oz * (s_close or 0) + cum_gold_oz * (g_close or 0)
        # Per-metal split (Charts pane stacks silver and gold value). Each
        # leg is NULL only if that metal is held and has no close yet.
        silver_value = None if (cum_silver_oz and s_close is None) else round(cum_silver_oz * (s_close or 0), 2)
        gold_value = None if (cum_gold_oz and g_close is None) else round(cum_gold_oz * (g_close or 0), 2)
        rows.append({
            "date": week,
            "spend": round(cum_spend, 2),
            "melt_value": None if melt is None else round(melt, 2),
            "gain": None if melt is None else round(melt - cum_spend, 2),
            "silver_oz": round(cum_silver_oz, 4),
            "gold_oz": round(cum_gold_oz, 4),
            "silver_value": silver_value,
            "gold_value": gold_value,
        })
    return rows


def acquisitions() -> dict:
    """Per-metal, per-purchase-date view answering "did that buy make my
    pile better or worse?" (mobile-spec.md Story S2). Descriptive facts
    only, computed at read time from stack.db items + settlement_price
    closes; nothing persisted.

    For each metal (silver, gold), purchases are grouped by purchase_date
    (same-date rows summed) and walked oldest to newest. Per date:
      - oz, paid, paid_per_oz  (paid is NULL if any row that date has no
        price — never a partial sum presented as the total)
      - close, premium_per_oz, premium_pct: paid_per_oz vs. that date's
        real daily close, as-of on-or-before (NULL if no close exists)
      - dca_before / dca_after / dca_change: the pile's average cost per
        oz (cumulative spend / cumulative oz) before and after this date
      - now_value, now_gain, now_gain_pct: this purchase at today's spot
    Bimetallic items and items with no purchase_date/weight are skipped.
    Returned newest first."""
    import bisect

    spot = _spot_prices()
    result = {"spot": spot, "silver": [], "gold": []}
    for metal, instrument in (("silver", "XAG_YAHOO_DAILY_CLOSE"), ("gold", "XAU_YAHOO_DAILY_CLOSE")):
        closes = {
            r["date"]: r["price"]
            for r in main_db.get_settlement_price_series(instrument)
            if r["price"] is not None
        }
        dates_sorted = sorted(closes)

        def close_asof(target: str):
            idx = bisect.bisect_right(dates_sorted, target)
            return closes[dates_sorted[idx - 1]] if idx else None

        by_date: dict[str, list[dict]] = {}
        for item in list_items():
            if item.get("metal") != metal or not item.get("purchase_date"):
                continue
            s_oz, g_oz = _total_weight_oz(item)
            oz = s_oz if metal == "silver" else g_oz
            if not oz:
                continue
            by_date.setdefault(item["purchase_date"], []).append({**item, "_oz": oz})

        cum_oz = 0.0
        cum_spend = 0.0
        cum_priced = True  # false once any earlier row lacked a price
        rows = []
        for d in sorted(by_date):
            group = by_date[d]
            oz = sum(i["_oz"] for i in group)
            priced = all(i.get("purchase_price") is not None for i in group)
            paid = sum(i["purchase_price"] for i in group) if priced else None
            paid_per_oz = paid / oz if paid is not None and oz else None
            close = close_asof(d)
            premium = paid_per_oz - close if paid_per_oz is not None and close is not None else None
            premium_pct = premium / close * 100 if premium is not None and close else None

            dca_before = cum_spend / cum_oz if cum_oz and cum_priced else None
            new_oz = cum_oz + oz
            new_priced = cum_priced and priced
            new_spend = cum_spend + (paid or 0)
            dca_after = new_spend / new_oz if new_oz and new_priced else None
            dca_change = dca_after - dca_before if dca_after is not None and dca_before is not None else None
            cum_oz, cum_spend, cum_priced = new_oz, new_spend, new_priced

            now_value = oz * spot[metal] if spot[metal] is not None else None
            now_gain = now_value - paid if now_value is not None and paid is not None else None
            now_gain_pct = now_gain / paid * 100 if now_gain is not None and paid else None

            rows.append({
                "date": d,
                "oz": oz,
                "paid": paid,
                "paid_per_oz": paid_per_oz,
                "close": close,
                "premium_per_oz": premium,
                "premium_pct": premium_pct,
                "dca_before": dca_before,
                "dca_after": dca_after,
                "dca_change": dca_change,
                "now_value": now_value,
                "now_gain": now_gain,
                "now_gain_pct": now_gain_pct,
                "purchases": [
                    {
                        "id": i["id"],
                        "description": i.get("description"),
                        "series": i.get("series"),
                        "count": i.get("count"),
                        "oz": i["_oz"],
                        "purchase_price": i.get("purchase_price"),
                    }
                    for i in group
                ],
            })
        result[metal] = list(reversed(rows))
    return result


def portfolio_summary() -> dict:
    spot = _spot_prices()
    items = list_items()
    total_spent = 0.0
    any_spent = False
    total_current_value = 0.0
    silver_oz_total = 0.0
    gold_oz_total = 0.0
    silver_value_total = 0.0
    gold_value_total = 0.0
    silver_spent_total = 0.0
    any_silver_spent = False
    gold_spent_total = 0.0
    any_gold_spent = False

    for item in items:
        valuation = compute_valuation(item, spot)
        if item.get("purchase_price") is not None:
            total_spent += item["purchase_price"]
            any_spent = True
            if item.get("metal") == "silver":
                silver_spent_total += item["purchase_price"]
                any_silver_spent = True
            elif item.get("metal") == "gold":
                gold_spent_total += item["purchase_price"]
                any_gold_spent = True
        melt_value = valuation["melt_value"]
        numismatic_value = item.get("numismatic_value")
        if melt_value is not None or numismatic_value is not None:
            total_current_value += (melt_value or 0) + (numismatic_value or 0)
        silver_total_oz, gold_total_oz = _total_weight_oz(item)
        if silver_total_oz:
            silver_oz_total += silver_total_oz
        if gold_total_oz:
            gold_oz_total += gold_total_oz
        if silver_total_oz and spot["silver"] is not None:
            silver_value_total += silver_total_oz * spot["silver"]
        if gold_total_oz and spot["gold"] is not None:
            gold_value_total += gold_total_oz * spot["gold"]

    total_gain = (total_current_value - total_spent) if any_spent else None
    total_gain_pct = (total_gain / total_spent * 100) if total_gain is not None and total_spent else None

    # Per-metal gain % — powers the "Held" summary's "(-17.2%)" annotation.
    # Compares each metal's live melt value against what was actually paid
    # for that metal, not the combined portfolio total (a silver-heavy
    # loss shouldn't be diluted by an unrelated gold gain or vice versa).
    silver_gain_pct = (
        (silver_value_total - silver_spent_total) / silver_spent_total * 100
        if any_silver_spent and silver_spent_total
        else None
    )
    gold_gain_pct = (
        (gold_value_total - gold_spent_total) / gold_spent_total * 100
        if any_gold_spent and gold_spent_total
        else None
    )

    # DCA (dollar-cost-average) — total spent on that metal / total real oz
    # held of that metal. NULL (not 0) if either side has no real data yet,
    # same nulls-over-zeros convention as every other valuation figure here.
    silver_dca = silver_spent_total / silver_oz_total if any_silver_spent and silver_oz_total else None
    gold_dca = gold_spent_total / gold_oz_total if any_gold_spent and gold_oz_total else None

    return {
        "total_spent": total_spent if any_spent else None,
        "total_current_value": total_current_value if items else None,
        "total_unrealized_gain": total_gain,
        "total_unrealized_gain_pct": total_gain_pct,
        "total_silver_oz": silver_oz_total,
        "total_gold_oz": gold_oz_total,
        "silver_gain_pct": silver_gain_pct,
        "gold_gain_pct": gold_gain_pct,
        "silver_dca": silver_dca,
        "gold_dca": gold_dca,
        "spot_silver": spot["silver"],
        "spot_gold": spot["gold"],
        "value_by_metal": {"silver": silver_value_total, "gold": gold_value_total},
    }


# --- Reference links ---------------------------------------------------


def add_link(item_id: int, url: str, label: str | None) -> int:
    if get_item(item_id) is None:
        raise HTTPException(404, f"No stack item with id {item_id}")
    if not url:
        raise HTTPException(400, "url is required")
    with stack_db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO stack_reference_links (stack_item_id, url, label) VALUES (?, ?, ?)",
            (item_id, url, label),
        )
        return cur.lastrowid


def list_links(item_id: int) -> list[dict]:
    with stack_db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM stack_reference_links WHERE stack_item_id = ? ORDER BY added_at", (item_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def delete_link(link_id: int):
    with stack_db.get_conn() as conn:
        conn.execute("DELETE FROM stack_reference_links WHERE id = ?", (link_id,))


# --- Photos --------------------------------------------------------------


def list_images(item_id: int) -> list[dict]:
    with stack_db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM stack_item_images WHERE stack_item_id = ? ORDER BY added_at", (item_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def _delete_image_file(relative_path: str):
    abs_path = os.path.join(stack_db.IMAGES_ROOT, relative_path)
    if os.path.exists(abs_path):
        os.remove(abs_path)


async def add_photo(item_id: int, upload: UploadFile, caption: str | None) -> dict:
    if get_item(item_id) is None:
        raise HTTPException(404, f"No stack item with id {item_id}")

    existing = list_images(item_id)
    if len(existing) >= MAX_PHOTOS_PER_ITEM:
        raise HTTPException(400, f"Item already has {MAX_PHOTOS_PER_ITEM} photos, the max allowed")

    contents = await upload.read()
    if len(contents) > MAX_PHOTO_BYTES:
        raise HTTPException(400, f"Photo exceeds {MAX_PHOTO_BYTES // (1024 * 1024)}MB limit")

    # UUID filename — the person never sees or chooses it, per spec section 5.
    ext = os.path.splitext(upload.filename or "")[1].lower() or ".jpg"
    filename = f"{uuid.uuid4().hex}{ext}"
    item_dir = os.path.join(stack_db.IMAGES_ROOT, str(item_id))
    os.makedirs(item_dir, exist_ok=True)
    abs_path = os.path.join(item_dir, filename)
    with open(abs_path, "wb") as f:
        f.write(contents)

    relative_path = f"{item_id}/{filename}"
    with stack_db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO stack_item_images (stack_item_id, file_path, caption) VALUES (?, ?, ?)",
            (item_id, relative_path, caption),
        )
        return {"id": cur.lastrowid, "stack_item_id": item_id, "file_path": relative_path, "caption": caption}


def delete_photo(photo_id: int):
    with stack_db.get_conn() as conn:
        row = conn.execute("SELECT * FROM stack_item_images WHERE id = ?", (photo_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"No photo with id {photo_id}")
        _delete_image_file(row["file_path"])
        conn.execute("DELETE FROM stack_item_images WHERE id = ?", (photo_id,))


def copy_photo_to_items(photo_id: int, target_item_ids: list[int]) -> dict:
    """Copies an existing photo (e.g. one shared box shot for a bulk lot)
    onto each target item — a real physical file copy per item, not a
    shared/reference-counted file, so each item's photo lifecycle stays
    fully independent (delete_photo on one item's copy never affects any
    other item's copy, same as if each had been uploaded separately).
    Skips (doesn't error) a target already at MAX_PHOTOS_PER_ITEM or a
    target that doesn't exist, and reports both back so the caller can
    show a real per-item outcome rather than an all-or-nothing failure.
    """
    with stack_db.get_conn() as conn:
        src = conn.execute("SELECT * FROM stack_item_images WHERE id = ?", (photo_id,)).fetchone()
    if src is None:
        raise HTTPException(404, f"No photo with id {photo_id}")
    src_abs_path = os.path.join(stack_db.IMAGES_ROOT, src["file_path"])
    if not os.path.exists(src_abs_path):
        raise HTTPException(404, f"Photo {photo_id}'s file is missing on disk")

    ext = os.path.splitext(src["file_path"])[1]
    copied, skipped_full, skipped_missing = [], [], []
    for item_id in target_item_ids:
        if get_item(item_id) is None:
            skipped_missing.append(item_id)
            continue
        if len(list_images(item_id)) >= MAX_PHOTOS_PER_ITEM:
            skipped_full.append(item_id)
            continue

        filename = f"{uuid.uuid4().hex}{ext}"
        item_dir = os.path.join(stack_db.IMAGES_ROOT, str(item_id))
        os.makedirs(item_dir, exist_ok=True)
        shutil.copyfile(src_abs_path, os.path.join(item_dir, filename))
        relative_path = f"{item_id}/{filename}"
        with stack_db.get_conn() as conn:
            conn.execute(
                "INSERT INTO stack_item_images (stack_item_id, file_path, caption) VALUES (?, ?, ?)",
                (item_id, relative_path, src["caption"]),
            )
        copied.append(item_id)

    return {"copied": copied, "skipped_full": skipped_full, "skipped_missing": skipped_missing}
