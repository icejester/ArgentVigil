"""Stack Tracker unit tests (specs/stackTracker-spec.md). Covers
backend/stack_db.py's schema/migration layer, backend/stack.py's CRUD,
bulk-entry expansion, valuation math, grading-service validation, photo
upload, reference links, and the route layer — plus a convention-suite
compatibility check for the ALLOWED_NON_DB_API / table-ownership guards.

Ground rules match tests/conftest.py's: no real upstream network calls, no
touching the real runtime/stack.db or runtime/stack_images/ (tmp_stack_db /
tmp_stack_images fixtures), real SQLite DDL/SQL exercised against a
throwaway file.
"""

import io
import re

import pytest

from backend import db as db_module
from backend import stack


# --- Schema / DB layer -----------------------------------------------------


def test_init_db_is_idempotent(tmp_stack_db):
    tmp_stack_db.init_db()
    tmp_stack_db.init_db()
    with tmp_stack_db.get_conn() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert {"stack_items", "stack_reference_links", "stack_item_images"} <= tables


def test_init_db_migrates_pre_rename_country_of_origin_column(tmp_stack_db, tmp_path):
    """Simulates a database created before the country_of_origin -> series
    rename: creates the old-shaped table directly, seeds a row, then
    confirms init_db()'s guarded ALTER TABLE RENAME COLUMN both succeeds
    and preserves the row's existing data under the new column name."""
    with tmp_stack_db.get_conn() as conn:
        conn.execute("ALTER TABLE stack_items RENAME COLUMN series TO country_of_origin")
        conn.execute(
            "INSERT INTO stack_items (description, metal, form, country_of_origin) "
            "VALUES ('pre-migration item', 'silver', 'coin', 'Canada')"
        )
    tmp_stack_db.init_db()
    with tmp_stack_db.get_conn() as conn:
        row = conn.execute(
            "SELECT series FROM stack_items WHERE description = 'pre-migration item'"
        ).fetchone()
    assert row["series"] == "Canada"  # preserved verbatim, not remapped into the new enum


def test_stack_tables_not_in_argentvigil_ddl():
    """The structural half of the isolation guarantee: stack.db's schema is
    a wholly separate DDL string from backend/db.py's, so
    tests/test_conventions.py's table-ownership scan (which only scans
    db_module.DDL) never needs a NON_SOURCE_TABLES entry for these tables."""
    assert "stack_items" not in db_module.DDL
    assert "stack_reference_links" not in db_module.DDL
    assert "stack_item_images" not in db_module.DDL


# --- CRUD --------------------------------------------------------------


def _base_fields(**overrides):
    fields = {
        "description": "2011 Reverse Proof Silver Maple",
        "metal": "silver",
        "form": "coin",
        "silver_weight_oz": 1.0,
        "gold_weight_oz": None,
        "count": 1,
        "purchase_date": "2024-01-01",
        "purchase_price": 30.0,
        "premium_paid": 5.0,
    }
    fields.update(overrides)
    return fields


def test_create_and_get_item_round_trip(tmp_stack_db):
    item_id = stack.create_item(_base_fields())
    item = stack.get_item(item_id)
    assert item["description"] == "2011 Reverse Proof Silver Maple"
    assert item["metal"] == "silver"
    assert item["silver_weight_oz"] == 1.0
    assert item["gold_weight_oz"] is None
    assert item["lot_id"] is None
    assert item["count"] == 1


def test_create_and_update_item_sub_type(tmp_stack_db):
    """sub_type (2026-09-20) — the optional second tier under series, e.g.
    'Barber Half' under 'US - Constitutional'. Freehand like series, no
    validation gate, round-trips through create/get/update same as any
    other nullable text field."""
    item_id = stack.create_item(_base_fields(series="US - Constitutional", sub_type="Barber Half"))
    item = stack.get_item(item_id)
    assert item["series"] == "US - Constitutional"
    assert item["sub_type"] == "Barber Half"

    stack.update_item(item_id, _base_fields(series="US - Constitutional", sub_type="Washington Quarter"))
    assert stack.get_item(item_id)["sub_type"] == "Washington Quarter"


def test_create_item_without_sub_type_leaves_it_null(tmp_stack_db):
    item_id = stack.create_item(_base_fields(series="Canadian Maple Leaf"))
    assert stack.get_item(item_id)["sub_type"] is None


def test_bulk_update_sub_type(tmp_stack_db):
    a = stack.create_item(_base_fields(series="US - Constitutional"))
    b = stack.create_item(_base_fields(series="US - Constitutional"))
    stack.bulk_update_items([a, b], {"sub_type": "Kennedy Half"})
    assert stack.get_item(a)["sub_type"] == "Kennedy Half"
    assert stack.get_item(b)["sub_type"] == "Kennedy Half"


def test_create_item_persists_every_nullable_numismatic_field(tmp_stack_db):
    item_id = stack.create_item(
        _base_fields(
            mint_year=2011,
            series="Canadian Maple Leaf",
            mint_mark=None,
            mintage=50000,
            grading_service="PCGS",
            grade="MS70",
            certification_number="12345678",
            numismatic_value=150.0,
            numismatic_value_as_of="2026-08-01",
            numismatic_notes="pop report checked",
        )
    )
    item = stack.get_item(item_id)
    assert item["mint_year"] == 2011
    assert item["series"] == "Canadian Maple Leaf"
    assert item["grading_service"] == "PCGS"
    assert item["grade"] == "MS70"
    assert item["numismatic_value"] == 150.0
    assert item["numismatic_value_as_of"] == "2026-08-01"


def test_create_item_defaults_count_to_one(tmp_stack_db):
    item_id = stack.create_item(_base_fields(count=None))
    assert stack.get_item(item_id)["count"] == 1


def test_unrated_bullion_shows_null_numismatic_value_never_zero(tmp_stack_db):
    item_id = stack.create_item(_base_fields(numismatic_value=None))
    item = stack.get_item(item_id)
    assert item["numismatic_value"] is None


def test_update_item(tmp_stack_db):
    item_id = stack.create_item(_base_fields())
    stack.update_item(item_id, _base_fields(description="Updated description", purchase_price=35.0))
    item = stack.get_item(item_id)
    assert item["description"] == "Updated description"
    assert item["purchase_price"] == 35.0


def test_update_missing_item_raises_404(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.update_item(999, _base_fields())
    assert getattr(exc_info.value, "status_code", None) == 404


def test_bulk_update_applies_only_specified_fields(tmp_stack_db):
    """The core semantic: an omitted field is untouched, not blanked —
    count (each item's own real per-unit quantity) must survive a bulk
    update to series/mint_year unchanged, and purchase_date must survive
    too when it's not one of the fields actually being updated."""
    ids = stack.create_bulk(
        _base_fields(series=None, purchase_date="2026-01-29", quantity=12, unit_price=114.87, purchase_price=None)
    )
    updated = stack.bulk_update_items(ids, {"series": "Canadian Maple Leaf", "mint_year": 2013})
    assert updated == 12
    for item_id in ids:
        item = stack.get_item(item_id)
        assert item["series"] == "Canadian Maple Leaf"
        assert item["mint_year"] == 2013
        assert item["purchase_date"] == "2026-01-29"  # untouched — not in this update's fields
        assert item["count"] == 1  # untouched


def test_bulk_update_can_apply_purchase_date(tmp_stack_db):
    """The user's real use case: mis-typed the date on a whole order,
    fixes all rows at once."""
    ids = stack.create_bulk(
        _base_fields(purchase_date="2026-01-29", quantity=12, unit_price=114.87, purchase_price=None)
    )
    stack.bulk_update_items(ids, {"purchase_date": "2026-01-30"})
    for item_id in ids:
        assert stack.get_item(item_id)["purchase_date"] == "2026-01-30"


def test_bulk_update_can_apply_notes_and_purchase_price(tmp_stack_db):
    ids = stack.create_bulk(_base_fields(quantity=3, unit_price=30.0, purchase_price=None))
    stack.bulk_update_items(ids, {"numismatic_notes": "found in wife's old collection", "purchase_price": 40.0})
    for item_id in ids:
        item = stack.get_item(item_id)
        assert item["numismatic_notes"] == "found in wife's old collection"
        assert item["purchase_price"] == 40.0


def test_bulk_update_series_accepts_freehand_text(tmp_stack_db):
    """Series is deliberately unvalidated — 'this DB is mine' per the user,
    so a casino chip or anything else not in the SERIES suggestion list is
    a perfectly valid value."""
    ids = [stack.create_item(_base_fields())]
    stack.bulk_update_items(ids, {"series": "Luxor"})
    assert stack.get_item(ids[0])["series"] == "Luxor"


def test_bulk_update_rejects_fields_outside_the_allowed_subset(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {"count": 5})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_lot_id(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {"lot_id": "hand-forged"})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_can_apply_grading_and_weight_fields(tmp_stack_db):
    """The field-set expansion: grading/mint-mark/weight fields, previously
    single-item-edit-only, are now bulk-updatable too."""
    ids = [stack.create_item(_base_fields()), stack.create_item(_base_fields())]
    updated = stack.bulk_update_items(ids, {
        "grading_service": "PCGS",
        "grade": "MS70",
        "certification_number": "12345",
        "mint_mark": "S",
        "mintage": 50000,
        "unit_weight_oz": 1.0,
        "premium_paid": 3.5,
    })
    assert updated == 2
    for item_id in ids:
        item = stack.get_item(item_id)
        assert item["grading_service"] == "PCGS"
        assert item["grade"] == "MS70"
        assert item["certification_number"] == "12345"
        assert item["mint_mark"] == "S"
        assert item["mintage"] == 50000
        assert item["unit_weight_oz"] == 1.0
        assert item["premium_paid"] == 3.5


def test_bulk_update_rejects_invalid_metal(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {"metal": "platinum"})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_invalid_form(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {"form": "ingot"})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_invalid_grading_service(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {"grading_service": "Not A Real Service"})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_empty_fields(tmp_stack_db):
    ids = [stack.create_item(_base_fields())]
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items(ids, {})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_empty_item_ids(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items([], {"series": "Canadian Maple Leaf"})
    assert getattr(exc_info.value, "status_code", None) == 400


def test_bulk_update_rejects_missing_item_id(tmp_stack_db):
    real_id = stack.create_item(_base_fields())
    with pytest.raises(Exception) as exc_info:
        stack.bulk_update_items([real_id, 999999], {"series": "Canadian Maple Leaf"})
    assert getattr(exc_info.value, "status_code", None) == 404
    # Nothing should have been applied to the real item either — fail before any write.
    assert stack.get_item(real_id)["series"] is None


def test_bulk_update_does_not_touch_unselected_items(tmp_stack_db):
    selected = [stack.create_item(_base_fields(series=None))]
    other = stack.create_item(_base_fields(series=None))
    stack.bulk_update_items(selected, {"series": "American Eagle"})
    assert stack.get_item(other)["series"] is None


def test_list_items(tmp_stack_db):
    stack.create_item(_base_fields(description="A"))
    stack.create_item(_base_fields(description="B"))
    items = stack.list_items()
    assert {i["description"] for i in items} == {"A", "B"}


@pytest.mark.asyncio
async def test_list_items_thumbnail_path(tmp_stack_db, tmp_stack_images):
    """list_items()'s thumbnail_path is the earliest-added photo's
    file_path — powers ItemList's per-row image without a per-item fetch.
    No photo -> None; one photo -> that photo; multiple -> the first one,
    while photo_count still reflects the real total for the "+N" badge."""
    no_photo_id = stack.create_item(_base_fields(description="No photo"))
    one_photo_id = stack.create_item(_base_fields(description="One photo"))
    many_photo_id = stack.create_item(_base_fields(description="Many photos"))

    first = await stack.add_photo(one_photo_id, _FakeUploadFile("a.jpg", b"x"), None)

    first_of_many = await stack.add_photo(many_photo_id, _FakeUploadFile("a.jpg", b"x"), None)
    await stack.add_photo(many_photo_id, _FakeUploadFile("b.jpg", b"x"), None)
    await stack.add_photo(many_photo_id, _FakeUploadFile("c.jpg", b"x"), None)

    items = {i["id"]: i for i in stack.list_items()}

    assert items[no_photo_id]["thumbnail_path"] is None
    assert items[no_photo_id]["photo_count"] == 0

    assert items[one_photo_id]["thumbnail_path"] == first["file_path"]
    assert items[one_photo_id]["photo_count"] == 1

    assert items[many_photo_id]["thumbnail_path"] == first_of_many["file_path"]
    assert items[many_photo_id]["photo_count"] == 3


def test_delete_item_removes_links_and_images(tmp_stack_db, tmp_stack_images):
    item_id = stack.create_item(_base_fields())
    stack.add_link(item_id, "https://numista.com/x", "Numista listing")
    stack.delete_item(item_id)
    assert stack.get_item(item_id) is None
    assert stack.list_links(item_id) == []
    assert stack.list_images(item_id) == []


def test_delete_missing_item_raises_404(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.delete_item(999)
    assert getattr(exc_info.value, "status_code", None) == 404


# --- Validation ----------------------------------------------------------


def test_create_item_rejects_invalid_metal(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.create_item(_base_fields(metal="platinum"))
    assert getattr(exc_info.value, "status_code", None) == 400


def test_create_item_rejects_invalid_form(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.create_item(_base_fields(form="ingot"))
    assert getattr(exc_info.value, "status_code", None) == 400


def test_create_item_rejects_empty_description(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.create_item(_base_fields(description=""))
    assert getattr(exc_info.value, "status_code", None) == 400


@pytest.mark.parametrize("service", stack.GRADING_SERVICES)
def test_grading_service_allowlist_accepts_known_values(tmp_stack_db, service):
    item_id = stack.create_item(_base_fields(grading_service=service))
    assert stack.get_item(item_id)["grading_service"] == service


def test_grading_service_rejects_unknown_value(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.create_item(_base_fields(grading_service="Some Random Service"))
    assert getattr(exc_info.value, "status_code", None) == 400


def test_grading_service_none_is_accepted(tmp_stack_db):
    item_id = stack.create_item(_base_fields(grading_service=None))
    assert stack.get_item(item_id)["grading_service"] is None


@pytest.mark.parametrize("series", stack.SERIES)
def test_series_quick_picks_are_all_accepted(tmp_stack_db, series):
    item_id = stack.create_item(_base_fields(series=series))
    assert stack.get_item(item_id)["series"] == series


def test_series_accepts_freehand_text_not_in_quick_picks(tmp_stack_db):
    """Series is deliberately unvalidated (per the user's 'this DB is
    mine' framing) — a casino chip's series, or anything else not in the
    SERIES suggestion list, is a legitimate value, not a 400."""
    item_id = stack.create_item(_base_fields(series="Luxor"))
    assert stack.get_item(item_id)["series"] == "Luxor"


def test_series_none_is_accepted_for_bars_and_generic_rounds(tmp_stack_db):
    item_id = stack.create_item(_base_fields(form="bar", series=None))
    assert stack.get_item(item_id)["series"] is None


# --- Bulk entry ------------------------------------------------------------


def test_bulk_entry_creates_n_rows_each_count_one_shared_lot_id(tmp_stack_db):
    ids = stack.create_bulk(_base_fields(quantity=14, unit_price=72.0, purchase_price=None))
    assert len(ids) == 14
    items = [stack.get_item(i) for i in ids]
    assert all(i["count"] == 1 for i in items)
    assert all(i["purchase_price"] == 72.0 for i in items)
    lot_ids = {i["lot_id"] for i in items}
    assert len(lot_ids) == 1
    assert None not in lot_ids


def test_bulk_entry_rejects_non_positive_quantity(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.create_bulk(_base_fields(quantity=0, unit_price=72.0))
    assert getattr(exc_info.value, "status_code", None) == 400


def test_plain_single_item_create_leaves_lot_id_null(tmp_stack_db):
    item_id = stack.create_item(_base_fields())
    assert stack.get_item(item_id)["lot_id"] is None


def test_deleting_one_bulk_row_leaves_lotmates_untouched(tmp_stack_db, tmp_stack_images):
    ids = stack.create_bulk(_base_fields(quantity=3, unit_price=10.0, purchase_price=None))
    stack.delete_item(ids[0])
    remaining = [stack.get_item(i) for i in ids[1:]]
    assert all(i is not None for i in remaining)
    assert stack.get_item(ids[0]) is None


# --- Valuation math --------------------------------------------------------


def _spot(silver=None, gold=None):
    return {"silver": silver, "gold": gold}


def test_melt_value_silver_only(tmp_stack_db):
    item = stack.get_item(stack.create_item(_base_fields(silver_weight_oz=2.0, gold_weight_oz=None, count=1)))
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=2000.0))
    assert valuation["melt_value"] == pytest.approx(60.0)


def test_melt_value_gold_only(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(
            _base_fields(metal="gold", silver_weight_oz=None, gold_weight_oz=1.0, count=1)
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=2000.0))
    assert valuation["melt_value"] == pytest.approx(2000.0)


def test_melt_value_bimetallic(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(
            _base_fields(metal="bimetallic", silver_weight_oz=1.0, gold_weight_oz=0.5, count=1)
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=2000.0))
    assert valuation["melt_value"] == pytest.approx(30.0 + 1000.0)


def test_melt_value_from_unit_weight_oz_junk_silver_quarters(tmp_stack_db):
    """The user's real use case: 14 quarters at 0.1808 oz actual silver
    content each -> 2.5312 oz total, computed by AV rather than
    hand-multiplied and typed in as a pre-computed total."""
    item = stack.get_item(
        stack.create_item(
            _base_fields(
                silver_weight_oz=None, gold_weight_oz=None,
                unit_weight_oz=0.1808, count=14,
            )
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    assert valuation["total_weight_oz"] == pytest.approx(0.1808 * 14)
    assert valuation["melt_value"] == pytest.approx(0.1808 * 14 * 30.0)


def test_unit_weight_oz_routes_to_gold_for_gold_metal(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(
            _base_fields(
                metal="gold", silver_weight_oz=None, gold_weight_oz=None,
                unit_weight_oz=1.0, count=2,
            )
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=2000.0))
    assert valuation["total_weight_oz"] == pytest.approx(2.0)
    assert valuation["melt_value"] == pytest.approx(4000.0)


def test_explicit_silver_weight_oz_wins_over_unit_weight_oz_if_both_set(tmp_stack_db):
    """The dormant per-item-weight path takes priority — unit_weight_oz is
    only consulted when silver_weight_oz/gold_weight_oz are both unset."""
    item = stack.get_item(
        stack.create_item(
            _base_fields(silver_weight_oz=5.0, gold_weight_oz=None, unit_weight_oz=1.0, count=1)
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    assert valuation["total_weight_oz"] == pytest.approx(5.0)


def test_melt_value_scales_with_count(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(_base_fields(silver_weight_oz=1.0, gold_weight_oz=None, count=3))
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    assert valuation["melt_value"] == pytest.approx(90.0)


def test_melt_value_null_when_spot_missing_never_falls_back_to_zero_or_stale(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(_base_fields(silver_weight_oz=1.0, gold_weight_oz=None, count=1))
    )
    valuation = stack.compute_valuation(item, _spot(silver=None, gold=None))
    assert valuation["melt_value"] is None


def test_melt_value_uses_real_argentvigil_spot_read(tmp_db, tmp_stack_db):
    """End-to-end through the real cross-read into argentvigil.db, not just
    the mockable compute_valuation(spot=...) path."""
    db_module.append_spot_price_ticks(
        [{"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 30.0, "change_pct_24h": None}]
    )
    item = stack.get_item(
        stack.create_item(_base_fields(silver_weight_oz=1.0, gold_weight_oz=None, count=1))
    )
    valuation = stack.compute_valuation(item)  # spot=None -> real read
    assert valuation["melt_value"] == pytest.approx(30.0)


def test_numismatic_premium_only_when_numismatic_value_set(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(_base_fields(silver_weight_oz=1.0, numismatic_value=150.0))
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    assert valuation["numismatic_premium"] == pytest.approx(120.0)

    item_no_num = stack.get_item(stack.create_item(_base_fields(silver_weight_oz=1.0, numismatic_value=None)))
    valuation_no_num = stack.compute_valuation(item_no_num, _spot(silver=30.0, gold=None))
    assert valuation_no_num["numismatic_premium"] is None


def test_unrealized_gain_bullion_only_not_zeroed_by_null_numismatic(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(
            _base_fields(silver_weight_oz=1.0, numismatic_value=None, purchase_price=20.0)
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    assert valuation["unrealized_gain"] == pytest.approx(10.0)
    assert valuation["unrealized_gain_pct"] == pytest.approx(50.0)


def test_unrealized_gain_folds_in_numismatic_value_when_present(tmp_stack_db):
    item = stack.get_item(
        stack.create_item(
            _base_fields(silver_weight_oz=1.0, numismatic_value=50.0, purchase_price=20.0)
        )
    )
    valuation = stack.compute_valuation(item, _spot(silver=30.0, gold=None))
    # melt 30 + numismatic 50 - purchase 20 = 60
    assert valuation["unrealized_gain"] == pytest.approx(60.0)


def test_portfolio_summary_rollup(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(silver_weight_oz=1.0, gold_weight_oz=None, count=1, purchase_price=25.0))
    stack.create_item(
        _base_fields(
            metal="gold", silver_weight_oz=None, gold_weight_oz=1.0, count=1, purchase_price=1900.0
        )
    )
    summary = stack.portfolio_summary()
    assert summary["total_spent"] == pytest.approx(25.0 + 1900.0)
    assert summary["total_silver_oz"] == pytest.approx(1.0)
    assert summary["total_gold_oz"] == pytest.approx(1.0)
    # No live spot in tmp_db here -> value_by_metal legs are 0 (no matching prices),
    # total_current_value only counts melt (None-safe) + numismatic (None) -> 0
    assert summary["value_by_metal"]["silver"] == pytest.approx(0.0)
    assert summary["value_by_metal"]["gold"] == pytest.approx(0.0)


def test_portfolio_summary_per_metal_gain_pct(tmp_db, tmp_stack_db):
    """Powers the 'Held' summary's (-17.2%) annotation — each metal's gain
    % compares that metal's live melt value against what was actually paid
    for that metal specifically, not the combined portfolio total."""
    db_module.append_spot_price_ticks([
        {"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 25.0, "change_pct_24h": None},
        {"instrument": "XAU_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 2200.0, "change_pct_24h": None},
    ])
    # 1oz silver bought for $30, now worth $25 -> -16.67%
    stack.create_item(_base_fields(metal="silver", unit_weight_oz=1.0, count=1, purchase_price=30.0))
    # 1oz gold bought for $2000, now worth $2200 -> +10%
    stack.create_item(
        _base_fields(metal="gold", silver_weight_oz=None, gold_weight_oz=None, unit_weight_oz=1.0, count=1, purchase_price=2000.0)
    )
    summary = stack.portfolio_summary()
    assert summary["silver_gain_pct"] == pytest.approx((25.0 - 30.0) / 30.0 * 100)
    assert summary["gold_gain_pct"] == pytest.approx((2200.0 - 2000.0) / 2000.0 * 100)


def test_portfolio_summary_per_metal_gain_pct_null_when_no_spend_in_that_metal(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(metal="silver", unit_weight_oz=1.0, count=1, purchase_price=30.0))
    summary = stack.portfolio_summary()
    assert summary["gold_gain_pct"] is None


def test_portfolio_summary_dca_per_metal(tmp_db, tmp_stack_db):
    """DCA = total spent on that metal / total real oz held of that metal —
    independent of gain %, and independent of the other metal's DCA."""
    db_module.append_spot_price_ticks([
        {"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 25.0, "change_pct_24h": None},
        {"instrument": "XAU_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 2200.0, "change_pct_24h": None},
    ])
    # 2oz silver total: 1oz@$30 + 1oz@$20 -> $50 / 2oz = $25/oz DCA
    stack.create_item(_base_fields(metal="silver", unit_weight_oz=1.0, count=1, purchase_price=30.0))
    stack.create_item(_base_fields(metal="silver", unit_weight_oz=1.0, count=1, purchase_price=20.0))
    stack.create_item(
        _base_fields(metal="gold", silver_weight_oz=None, gold_weight_oz=None, unit_weight_oz=1.0, count=1, purchase_price=2000.0)
    )
    summary = stack.portfolio_summary()
    assert summary["silver_dca"] == pytest.approx(25.0)
    assert summary["gold_dca"] == pytest.approx(2000.0)
    assert summary["spot_silver"] == pytest.approx(25.0)
    assert summary["spot_gold"] == pytest.approx(2200.0)


def test_portfolio_summary_dca_null_when_no_spend_in_that_metal(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(metal="silver", unit_weight_oz=1.0, count=1, purchase_price=30.0))
    summary = stack.portfolio_summary()
    assert summary["gold_dca"] is None


def test_portfolio_summary_empty_portfolio(tmp_db, tmp_stack_db):
    summary = stack.portfolio_summary()
    assert summary["total_spent"] is None
    assert summary["silver_gain_pct"] is None
    assert summary["gold_gain_pct"] is None
    assert summary["silver_dca"] is None
    assert summary["gold_dca"] is None
    assert summary["total_current_value"] is None


def test_series_summary_groups_by_series(tmp_db, tmp_stack_db):
    stack.create_bulk(
        _base_fields(series="Canadian Maple Leaf", quantity=37, unit_price=30.0, purchase_price=None)
    )
    stack.create_item(_base_fields(series="American Eagle", purchase_price=35.0))
    summary = stack.series_summary()
    labels = {g["label"]: g for g in summary}
    assert labels["Canadian Maple Leaf"]["item_count"] == 37
    assert labels["Canadian Maple Leaf"]["total_count"] == 37
    assert labels["American Eagle"]["item_count"] == 1


def test_series_summary_groups_unseriesed_items_by_description(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(description="10oz generic bar", form="bar", series=None))
    stack.create_item(_base_fields(description="10oz generic bar", form="bar", series=None))
    summary = stack.series_summary()
    labels = {g["label"]: g for g in summary}
    assert labels["10oz generic bar"]["item_count"] == 2
    assert labels["10oz generic bar"]["series"] is None


def test_series_summary_empty_portfolio(tmp_db, tmp_stack_db):
    assert stack.series_summary() == []


def test_series_summary_includes_total_weight_oz(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(series="American Eagle", unit_weight_oz=1.0, count=3, purchase_price=None))
    summary = stack.series_summary()
    labels = {g["label"]: g for g in summary}
    assert labels["American Eagle"]["total_weight_oz"] == pytest.approx(3.0)


def test_date_summary_groups_by_purchase_date(tmp_db, tmp_stack_db):
    stack.create_bulk(
        _base_fields(purchase_date="2026-01-30", quantity=3, unit_price=30.0, purchase_price=None)
    )
    stack.create_item(_base_fields(purchase_date="2026-02-01", purchase_price=35.0))
    summary = stack.date_summary()
    labels = {g["label"]: g for g in summary}
    assert labels["2026-01-30"]["item_count"] == 3
    assert labels["2026-01-30"]["purchase_date"] == "2026-01-30"
    assert labels["2026-02-01"]["item_count"] == 1


def test_date_summary_sorted_newest_first(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(purchase_date="2026-01-01", purchase_price=10.0))
    stack.create_item(_base_fields(purchase_date="2026-06-01", purchase_price=10.0))
    stack.create_item(_base_fields(purchase_date="2026-03-01", purchase_price=10.0))
    summary = stack.date_summary()
    assert [g["label"] for g in summary] == ["2026-06-01", "2026-03-01", "2026-01-01"]


def test_date_summary_groups_missing_dates_into_one_unknown_bucket(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(purchase_date=None, purchase_price=10.0))
    stack.create_item(_base_fields(purchase_date=None, purchase_price=10.0))
    summary = stack.date_summary()
    labels = {g["label"]: g for g in summary}
    assert labels["Unknown date"]["item_count"] == 2
    assert labels["Unknown date"]["purchase_date"] is None


def test_date_summary_includes_oz_and_melt_totals(tmp_db, tmp_stack_db):
    stack.create_item(
        _base_fields(purchase_date="2026-01-30", unit_weight_oz=1.0, count=2, purchase_price=60.0)
    )
    db_module.append_spot_price_ticks(
        [{"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 30.0, "change_pct_24h": None}]
    )
    summary = stack.date_summary()
    group = summary[0]
    assert group["total_weight_oz"] == pytest.approx(2.0)
    assert group["total_melt_value"] == pytest.approx(60.0)
    assert group["total_spent"] == pytest.approx(60.0)


def test_date_summary_empty_portfolio(tmp_db, tmp_stack_db):
    assert stack.date_summary() == []


# --- Timeseries (cost basis vs. current melt value over time) ------------


def test_timeseries_cumulative_spend_and_oz(tmp_db, tmp_stack_db):
    stack.create_item(
        _base_fields(purchase_date="2026-01-01", unit_weight_oz=1.0, count=1, purchase_price=30.0)
    )
    stack.create_item(
        _base_fields(purchase_date="2026-01-03", unit_weight_oz=1.0, count=2, purchase_price=62.0)
    )
    rows = stack.timeseries()
    assert [r["date"] for r in rows] == ["2026-01-01", "2026-01-03"]
    assert rows[0]["day_spend"] == pytest.approx(30.0)
    assert rows[0]["cumulative_spend"] == pytest.approx(30.0)
    assert rows[0]["cumulative_silver_oz"] == pytest.approx(1.0)
    assert rows[1]["day_spend"] == pytest.approx(62.0)
    assert rows[1]["cumulative_spend"] == pytest.approx(92.0)
    assert rows[1]["cumulative_silver_oz"] == pytest.approx(3.0)


def test_timeseries_uses_live_spot_for_cumulative_melt_value(tmp_db, tmp_stack_db):
    db_module.append_spot_price_ticks(
        [{"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 40.0, "change_pct_24h": None}]
    )
    stack.create_item(
        _base_fields(purchase_date="2026-01-01", unit_weight_oz=1.0, count=2, purchase_price=50.0)
    )
    rows = stack.timeseries()
    # 2 oz held as of this date x TODAY's $40 spot, not the $25/oz paid
    assert rows[0]["cumulative_melt_value"] == pytest.approx(80.0)


def test_timeseries_multiple_dates_accumulate_correctly(tmp_db, tmp_stack_db):
    db_module.append_spot_price_ticks(
        [{"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 30.0, "change_pct_24h": None}]
    )
    stack.create_item(_base_fields(purchase_date="2026-02-01", unit_weight_oz=1.0, count=1, purchase_price=25.0))
    stack.create_item(_base_fields(purchase_date="2026-01-01", unit_weight_oz=1.0, count=1, purchase_price=25.0))
    rows = stack.timeseries()
    assert [r["date"] for r in rows] == ["2026-01-01", "2026-02-01"]
    assert rows[0]["cumulative_silver_oz"] == pytest.approx(1.0)
    assert rows[1]["cumulative_silver_oz"] == pytest.approx(2.0)
    assert rows[1]["cumulative_melt_value"] == pytest.approx(60.0)


def test_timeseries_excludes_items_with_no_purchase_date(tmp_db, tmp_stack_db):
    stack.create_item(_base_fields(purchase_date=None, purchase_price=25.0))
    assert stack.timeseries() == []


def test_timeseries_empty_portfolio(tmp_db, tmp_stack_db):
    assert stack.timeseries() == []


# --- value_history: REAL historical weekly melt-vs-cost-basis -----------


def test_value_history_uses_real_weekly_closes_not_todays_spot(tmp_db, tmp_stack_db):
    """value_history() values each week at that week's REAL silver close
    (settlement_price XAG_YAHOO_DAILY_CLOSE), not today's spot applied
    backward the way timeseries() does — the whole point of the feature."""
    # Real close series: $30/oz through mid-Jan, $40/oz after.
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
        {"date": "2026-01-19", "price": 40.0, "session": "daily"},
    ])
    # Today's spot is deliberately different again ($99) — must NOT be used.
    db_module.append_spot_price_ticks(
        [{"instrument": "XAG_SPOT", "ts": "2026-08-01T00:00:00Z", "price": 99.0, "change_pct_24h": None}]
    )
    stack.create_item(
        _base_fields(series="Test Series", purchase_date="2026-01-05",
                     unit_weight_oz=1.0, count=2, purchase_price=55.0)
    )
    rows = stack.value_history(series=["Test Series"])
    assert rows, "expected weekly rows"
    assert rows[0]["date"] == "2026-01-05"
    # Week of purchase: 2 oz x real $30 close = $60 melt, spend $55 -> gain +5
    assert rows[0]["melt_value"] == pytest.approx(60.0)
    assert rows[0]["gain"] == pytest.approx(5.0)
    # A later week (>= 2026-01-19) picks up the real $40 close -> $80 melt, +25
    later = [r for r in rows if r["date"] >= "2026-01-19"]
    assert later and later[0]["melt_value"] == pytest.approx(80.0)
    assert later[0]["gain"] == pytest.approx(25.0)


def test_value_history_series_filter_scopes_to_one_series(tmp_db, tmp_stack_db):
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="Keep", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=1, purchase_price=25.0))
    stack.create_item(_base_fields(series="Drop", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=5, purchase_price=200.0))
    rows = stack.value_history(series=["Keep"])
    # Only the 1-oz "Keep" item: melt = 1 x $30 = $30, not 6 oz.
    assert rows[0]["melt_value"] == pytest.approx(30.0)


def test_value_history_null_melt_when_no_real_close_yet(tmp_db, tmp_stack_db):
    """A week before any real close exists for a metal actually held gets
    melt_value/gain NULL — nulls over zeros, no today's-spot fallback."""
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-06-01", "price": 30.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="Early", purchase_date="2026-01-01",
                                   unit_weight_oz=1.0, count=1, purchase_price=25.0))
    rows = stack.value_history(series=["Early"])
    # First week (2026-01-01) predates the only real close (2026-06-01).
    assert rows[0]["melt_value"] is None
    assert rows[0]["gain"] is None
    # A week on/after 2026-06-01 has a real value again.
    assert any(r["melt_value"] is not None for r in rows)


def test_value_history_empty_for_unknown_series(tmp_db, tmp_stack_db):
    assert stack.value_history(series=["Nope"]) == []


def test_value_history_accepts_multiple_series(tmp_db, tmp_stack_db):
    """The multi-select legend passes a list — value_history sums oz/spend
    across every selected series-key, same as the whole-stack case scoped
    to a subset."""
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="A", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=1, purchase_price=25.0))
    stack.create_item(_base_fields(series="B", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=2, purchase_price=55.0))
    stack.create_item(_base_fields(series="C", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=9, purchase_price=300.0))
    rows = stack.value_history(series=["A", "B"])
    # A (1 oz) + B (2 oz) = 3 oz x $30 = $90 melt, spend 25+55 = $80 -> +10.
    # C is excluded.
    assert rows[0]["melt_value"] == pytest.approx(90.0)
    assert rows[0]["gain"] == pytest.approx(10.0)


def test_value_history_none_or_empty_list_is_whole_stack(tmp_db, tmp_stack_db):
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="A", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=1, purchase_price=25.0))
    stack.create_item(_base_fields(series="B", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, count=1, purchase_price=25.0))
    # Both None and [] mean "no filter" -> whole stack (2 oz x $30 = $60).
    for arg in (None, []):
        rows = stack.value_history(series=arg)
        assert rows[0]["melt_value"] == pytest.approx(60.0)


def test_value_history_metal_filter(tmp_db, tmp_stack_db):
    """The tab's All/Silver/Gold dropdown reaches this via ?metal= — a
    'silver' filter drops gold items from the oz/spend accumulation."""
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    db_module.upsert_settlement_price_rows("XAU_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 2000.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="S", metal="silver", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, gold_weight_oz=None, count=2, purchase_price=55.0))
    stack.create_item(_base_fields(series="G", metal="gold", purchase_date="2026-01-05",
                                   unit_weight_oz=0.1, silver_weight_oz=None, gold_weight_oz=None,
                                   count=1, purchase_price=210.0))
    # Silver only: 2 oz x $30 = $60 melt, $55 spend -> +5. Gold excluded.
    s_rows = stack.value_history(metal="silver")
    assert s_rows[0]["melt_value"] == pytest.approx(60.0)
    assert s_rows[0]["gain"] == pytest.approx(5.0)
    # Gold only: 0.1 oz x $2000 = $200 melt, $210 spend -> -10.
    g_rows = stack.value_history(metal="gold")
    assert g_rows[0]["melt_value"] == pytest.approx(200.0)
    assert g_rows[0]["gain"] == pytest.approx(-10.0)
    # An unrecognized metal value is ignored (no filter).
    both = stack.value_history(metal="platinum")
    assert both[0]["melt_value"] == pytest.approx(260.0)



def test_value_history_splits_value_and_oz_by_metal(tmp_db, tmp_stack_db):
    """Charts pane stacks silver and gold value: each row carries per-metal
    oz and value that sum to melt_value."""
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    db_module.upsert_settlement_price_rows("XAU_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 2000.0, "session": "daily"},
    ])
    stack.create_item(_base_fields(series="S", metal="silver", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, gold_weight_oz=None, count=2, purchase_price=55.0))
    stack.create_item(_base_fields(series="G", metal="gold", purchase_date="2026-01-05",
                                   unit_weight_oz=0.1, silver_weight_oz=None, gold_weight_oz=None,
                                   count=1, purchase_price=210.0))
    r = stack.value_history()[0]
    assert r["silver_oz"] == pytest.approx(2.0)
    assert r["gold_oz"] == pytest.approx(0.1)
    assert r["silver_value"] == pytest.approx(60.0)
    assert r["gold_value"] == pytest.approx(200.0)
    assert r["silver_value"] + r["gold_value"] == pytest.approx(r["melt_value"])


def test_value_history_metal_leg_null_without_close(tmp_db, tmp_stack_db):
    """A held metal with no close yet is NULL on its own leg, never 0; a
    metal not held is a real 0."""
    stack.create_item(_base_fields(series="S", metal="silver", purchase_date="2026-01-05",
                                   unit_weight_oz=1.0, gold_weight_oz=None, count=1, purchase_price=30.0))
    r = stack.value_history()[0]
    assert r["silver_value"] is None
    assert r["gold_value"] == 0
    assert r["melt_value"] is None

# --- Reference links ---------------------------------------------------


def test_add_and_list_and_delete_link(tmp_stack_db):
    item_id = stack.create_item(_base_fields())
    link_id = stack.add_link(item_id, "https://numista.com/x", "Numista listing")
    links = stack.list_links(item_id)
    assert len(links) == 1
    assert links[0]["url"] == "https://numista.com/x"
    assert links[0]["stack_item_id"] == item_id

    stack.delete_link(link_id)
    assert stack.list_links(item_id) == []


def test_add_link_requires_url(tmp_stack_db):
    item_id = stack.create_item(_base_fields())
    with pytest.raises(Exception) as exc_info:
        stack.add_link(item_id, "", "label")
    assert getattr(exc_info.value, "status_code", None) == 400


def test_add_link_to_missing_item_raises_404(tmp_stack_db):
    with pytest.raises(Exception) as exc_info:
        stack.add_link(999, "https://numista.com/x", None)
    assert getattr(exc_info.value, "status_code", None) == 404


# --- Photos --------------------------------------------------------------


class _FakeUploadFile:
    """Minimal stand-in for fastapi.UploadFile in a pure-unit (non-route)
    test — real multipart parsing is exercised separately at the route
    level via stack_client."""

    def __init__(self, filename, content: bytes):
        self.filename = filename
        self._content = content

    async def read(self):
        return self._content


@pytest.mark.asyncio
async def test_add_photo_writes_file_and_row(tmp_stack_db, tmp_stack_images):
    item_id = stack.create_item(_base_fields())
    photo = await stack.add_photo(item_id, _FakeUploadFile("original_name.jpg", b"fake image bytes"), "obverse")
    assert photo["stack_item_id"] == item_id
    assert photo["caption"] == "obverse"
    # UUID filename — never the client's original filename
    assert "original_name" not in photo["file_path"]
    assert photo["file_path"].startswith(f"{item_id}/")

    import os

    abs_path = os.path.join(tmp_stack_images, photo["file_path"])
    assert os.path.exists(abs_path)
    with open(abs_path, "rb") as f:
        assert f.read() == b"fake image bytes"


@pytest.mark.asyncio
async def test_add_photo_rejects_sixth_photo(tmp_stack_db, tmp_stack_images):
    item_id = stack.create_item(_base_fields())
    for i in range(stack.MAX_PHOTOS_PER_ITEM):
        await stack.add_photo(item_id, _FakeUploadFile(f"p{i}.jpg", b"x"), None)
    with pytest.raises(Exception) as exc_info:
        await stack.add_photo(item_id, _FakeUploadFile("one_too_many.jpg", b"x"), None)
    assert getattr(exc_info.value, "status_code", None) == 400


@pytest.mark.asyncio
async def test_add_photo_rejects_oversized_file(tmp_stack_db, tmp_stack_images):
    item_id = stack.create_item(_base_fields())
    oversized = b"x" * (stack.MAX_PHOTO_BYTES + 1)
    with pytest.raises(Exception) as exc_info:
        await stack.add_photo(item_id, _FakeUploadFile("big.jpg", oversized), None)
    assert getattr(exc_info.value, "status_code", None) == 400


@pytest.mark.asyncio
async def test_add_photo_to_missing_item_raises_404(tmp_stack_db, tmp_stack_images):
    with pytest.raises(Exception) as exc_info:
        await stack.add_photo(999, _FakeUploadFile("x.jpg", b"x"), None)
    assert getattr(exc_info.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_delete_photo_removes_row_and_file(tmp_stack_db, tmp_stack_images):
    item_id = stack.create_item(_base_fields())
    photo = await stack.add_photo(item_id, _FakeUploadFile("p.jpg", b"x"), None)

    import os

    abs_path = os.path.join(tmp_stack_images, photo["file_path"])
    assert os.path.exists(abs_path)

    stack.delete_photo(photo["id"])
    assert stack.list_images(item_id) == []
    assert not os.path.exists(abs_path)


def test_delete_missing_photo_raises_404(tmp_stack_db, tmp_stack_images):
    with pytest.raises(Exception) as exc_info:
        stack.delete_photo(999)
    assert getattr(exc_info.value, "status_code", None) == 404


# --- Route-level tests ---------------------------------------------------


@pytest.mark.asyncio
async def test_route_create_and_list_items(stack_client):
    resp = await stack_client.post(
        "/api/stack/items",
        json=_base_fields(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    item_id = body["data"]["id"]

    resp = await stack_client.get("/api/stack/items/db")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert any(i["id"] == item_id for i in body["data"])


@pytest.mark.asyncio
async def test_route_item_detail_includes_images_and_links(stack_client):
    resp = await stack_client.post("/api/stack/items", json=_base_fields())
    item_id = resp.json()["data"]["id"]

    resp = await stack_client.post(
        f"/api/stack/items/{item_id}/links", json={"url": "https://numista.com/x", "label": "listing"}
    )
    assert resp.status_code == 200

    resp = await stack_client.get(f"/api/stack/items/{item_id}/db")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["id"] == item_id
    assert len(data["reference_links"]) == 1
    assert data["images"] == []


@pytest.mark.asyncio
async def test_route_detail_404_for_missing_item(stack_client):
    resp = await stack_client.get("/api/stack/items/999999/db")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_route_bulk_create(stack_client):
    resp = await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(quantity=3, unit_price=10.0, purchase_price=None),
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data["ids"]) == 3
    assert data["lot_id"] is not None


@pytest.mark.asyncio
async def test_route_series_summary(stack_client):
    await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(series="Canadian Maple Leaf", quantity=37, unit_price=30.0, purchase_price=None),
    )
    resp = await stack_client.get("/api/stack/series-summary/db")
    assert resp.status_code == 200
    data = resp.json()["data"]
    group = next(g for g in data if g["label"] == "Canadian Maple Leaf")
    assert group["item_count"] == 37


@pytest.mark.asyncio
async def test_route_date_summary(stack_client):
    await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(purchase_date="2026-01-30", quantity=5, unit_price=30.0, purchase_price=None),
    )
    resp = await stack_client.get("/api/stack/date-summary/db")
    assert resp.status_code == 200
    data = resp.json()["data"]
    group = next(g for g in data if g["label"] == "2026-01-30")
    assert group["item_count"] == 5


@pytest.mark.asyncio
async def test_route_timeseries(stack_client):
    await stack_client.post(
        "/api/stack/items", json=_base_fields(purchase_date="2026-01-30", purchase_price=30.0)
    )
    resp = await stack_client.get("/api/stack/timeseries/db")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 1
    assert data[0]["date"] == "2026-01-30"
    assert data[0]["cumulative_spend"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_route_value_history(stack_client):
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2026-01-05", "price": 30.0, "session": "daily"},
    ])
    await stack_client.post(
        "/api/stack/items",
        json=_base_fields(series="Route Series", purchase_date="2026-01-05",
                          unit_weight_oz=1.0, count=1, purchase_price=25.0),
    )
    resp = await stack_client.get("/api/stack/value-history/db", params={"series": "Route Series"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data and data[0]["date"] == "2026-01-05"
    assert data[0]["melt_value"] == pytest.approx(30.0)
    assert data[0]["gain"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_route_update_and_delete_item(stack_client):
    resp = await stack_client.post("/api/stack/items", json=_base_fields())
    item_id = resp.json()["data"]["id"]

    resp = await stack_client.put(
        f"/api/stack/items/{item_id}", json=_base_fields(description="Updated via route")
    )
    assert resp.status_code == 200

    resp = await stack_client.get(f"/api/stack/items/{item_id}/db")
    assert resp.json()["data"]["description"] == "Updated via route"

    resp = await stack_client.delete(f"/api/stack/items/{item_id}")
    assert resp.status_code == 200

    resp = await stack_client.get(f"/api/stack/items/{item_id}/db")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_route_bulk_update(stack_client):
    resp = await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(series=None, quantity=12, unit_price=114.87, purchase_price=None),
    )
    ids = resp.json()["data"]["ids"]

    resp = await stack_client.post(
        "/api/stack/items/bulk-update",
        json={"item_ids": ids, "fields": {"series": "Canadian Maple Leaf", "mint_year": 2013}},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["updated"] == 12

    resp = await stack_client.get(f"/api/stack/items/{ids[0]}/db")
    item = resp.json()["data"]
    assert item["series"] == "Canadian Maple Leaf"
    assert item["mint_year"] == 2013


@pytest.mark.asyncio
async def test_route_bulk_update_purchase_date(stack_client):
    resp = await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(purchase_date="2026-01-29", quantity=5, unit_price=30.0, purchase_price=None),
    )
    ids = resp.json()["data"]["ids"]
    resp = await stack_client.post(
        "/api/stack/items/bulk-update",
        json={"item_ids": ids, "fields": {"purchase_date": "2026-01-30"}},
    )
    assert resp.status_code == 200
    resp = await stack_client.get(f"/api/stack/items/{ids[0]}/db")
    assert resp.json()["data"]["purchase_date"] == "2026-01-30"


@pytest.mark.asyncio
async def test_route_bulk_update_rejects_disallowed_field(stack_client):
    resp = await stack_client.post("/api/stack/items", json=_base_fields())
    item_id = resp.json()["data"]["id"]
    resp = await stack_client.post(
        "/api/stack/items/bulk-update",
        json={"item_ids": [item_id], "fields": {"count": 5}},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_route_bulk_update_price_and_notes(stack_client):
    resp = await stack_client.post(
        "/api/stack/items/bulk",
        json=_base_fields(quantity=3, unit_price=30.0, purchase_price=None),
    )
    ids = resp.json()["data"]["ids"]
    resp = await stack_client.post(
        "/api/stack/items/bulk-update",
        json={"item_ids": ids, "fields": {"purchase_price": 35.0, "numismatic_notes": "corrected price"}},
    )
    assert resp.status_code == 200
    resp = await stack_client.get(f"/api/stack/items/{ids[0]}/db")
    item = resp.json()["data"]
    assert item["purchase_price"] == 35.0
    assert item["numismatic_notes"] == "corrected price"


@pytest.mark.asyncio
async def test_route_invalid_metal_returns_400(stack_client):
    resp = await stack_client.post("/api/stack/items", json=_base_fields(metal="platinum"))
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_route_summary(stack_client):
    resp = await stack_client.get("/api/stack/summary/db")
    assert resp.status_code == 200
    assert resp.json()["success"] is True


@pytest.mark.asyncio
async def test_stack_tab_is_pinnable(stack_client):
    """Regression test: the Stack nav tab existed in frontend/src/App.jsx's
    SECTIONS but was never added to main.py's _VALID_NAV_SECTIONS allowlist,
    so pinning it 400'd silently (the frontend's togglePin doesn't surface
    POST errors) — confirmed live against the running app before this fix."""
    resp = await stack_client.post("/api/ui/pinned-section", json={"section": "stack"})
    assert resp.status_code == 200
    assert resp.json()["data"]["pinned_section"] == "stack"

    resp = await stack_client.get("/api/ui/pinned-section")
    assert resp.json()["data"]["pinned_section"] == "stack"


@pytest.mark.asyncio
async def test_route_photo_upload_and_delete(stack_client):
    resp = await stack_client.post("/api/stack/items", json=_base_fields())
    item_id = resp.json()["data"]["id"]

    files = {"file": ("photo.jpg", io.BytesIO(b"fake jpeg bytes"), "image/jpeg")}
    resp = await stack_client.post(
        f"/api/stack/items/{item_id}/photos", files=files, data={"caption": "obverse"}
    )
    assert resp.status_code == 200
    photo = resp.json()["data"]
    assert photo["caption"] == "obverse"

    resp = await stack_client.delete(f"/api/stack/photos/{photo['id']}")
    assert resp.status_code == 200


# Note: the /stack_images StaticFiles mount binds its directory at app
# construction/import time (starlette.staticfiles.StaticFiles stores
# `directory` in __init__), so it can't be redirected to tmp_stack_images
# via monkeypatch the way stack_db.get_conn()/IMAGES_ROOT-consuming
# functions can — that's a real limitation of this route specifically, not
# of test coverage generally. File-write/delete-on-disk behavior is fully
# covered at the unit level (test_add_photo_writes_file_and_row,
# test_delete_photo_removes_row_and_file); the static-serving route itself
# is a one-line passthrough with no logic of its own to regress.


# --- Convention-suite compatibility ---------------------------------------


def test_stack_routes_covered_by_allowed_non_db_api():
    """The mutating /api/stack/* routes (POST/PUT/DELETE) aren't /db-suffixed
    reads — confirm tests/test_conventions.py's ALLOWED_NON_DB_API carries a
    "/api/stack/" entry so the frontend-fetch-scan guard doesn't flag them."""
    from tests import test_conventions

    assert any(
        prefix.startswith("/api/stack/") for prefix in test_conventions.ALLOWED_NON_DB_API
    ), "ALLOWED_NON_DB_API needs a /api/stack/ entry for Stack Tracker's CRUD routes"


# --- acquisitions() (mobile-spec.md Story S2) ------------------------------


def _acq_setup(tmp_db, monkeypatch, silver_spot=40.0):
    monkeypatch.setattr(stack, "_spot_prices", lambda: {"silver": silver_spot, "gold": None})
    tmp_db.upsert_settlement_price_rows(
        "XAG_YAHOO_DAILY_CLOSE",
        [
            {"date": "2026-01-02", "price": 28.0, "session": "daily"},
            {"date": "2026-02-03", "price": 32.0, "session": "daily"},
        ],
    )


def _silver(date, price, oz=10.0, count=1):
    return stack.create_item(
        {"description": "bar", "metal": "silver", "form": "bar", "unit_weight_oz": oz, "count": count,
         "purchase_date": date, "purchase_price": price}
    )


def test_acquisitions_dca_before_after_and_premium(tmp_db, tmp_stack_db, monkeypatch):
    _acq_setup(tmp_db, monkeypatch)
    _silver("2026-01-05", 300.0)   # 30/oz vs 28 close -> +2 premium
    _silver("2026-02-04", 360.0)   # 36/oz vs 32 close -> +4 premium
    rows = stack.acquisitions()["silver"]
    assert [r["date"] for r in rows] == ["2026-02-04", "2026-01-05"]  # newest first
    first, second = rows[1], rows[0]
    assert first["dca_before"] is None and first["dca_after"] == pytest.approx(30.0)
    assert first["premium_per_oz"] == pytest.approx(2.0)
    assert second["dca_before"] == pytest.approx(30.0)
    assert second["dca_after"] == pytest.approx(33.0)
    assert second["dca_change"] == pytest.approx(3.0)
    assert second["now_value"] == pytest.approx(400.0)
    assert second["now_gain"] == pytest.approx(40.0)


def test_acquisitions_same_date_rows_are_summed(tmp_db, tmp_stack_db, monkeypatch):
    _acq_setup(tmp_db, monkeypatch)
    _silver("2026-01-05", 300.0)
    _silver("2026-01-05", 320.0)
    rows = stack.acquisitions()["silver"]
    assert len(rows) == 1
    assert rows[0]["oz"] == pytest.approx(20.0) and rows[0]["paid"] == pytest.approx(620.0)
    assert len(rows[0]["purchases"]) == 2


def test_acquisitions_nulls_not_zeros(tmp_db, tmp_stack_db, monkeypatch):
    _acq_setup(tmp_db, monkeypatch, silver_spot=None)
    _silver("2005-01-05", 300.0)   # predates every close
    stack.create_item({"description": "x", "metal": "silver", "form": "bar", "unit_weight_oz": 1, "purchase_date": "2026-02-10"})  # no price
    rows = stack.acquisitions()["silver"]
    unpriced, old = rows[0], rows[1]
    assert old["close"] is None and old["premium_per_oz"] is None
    assert old["now_value"] is None and old["now_gain"] is None
    assert unpriced["paid"] is None and unpriced["dca_after"] is None


async def test_acquisitions_route(client, tmp_stack_db, monkeypatch):
    monkeypatch.setattr(stack, "_spot_prices", lambda: {"silver": 40.0, "gold": None})
    r = await client.get("/api/v1/stack/acquisitions/db")
    assert r.status_code == 200
    assert r.json()["data"]["silver"] == [] and r.json()["data"]["gold"] == []


# --- Stack Lens Story #1: purchase-date spots (invented data only) ---------


def _seed_lens_closes(tmp_db_fixture=None):
    db_module.upsert_settlement_price_rows("XAG_YAHOO_DAILY_CLOSE", [
        {"date": "2025-06-02", "price": 30.0, "session": "daily"},   # Mon
        {"date": "2025-06-06", "price": 33.0, "session": "daily"},   # Fri
    ])
    db_module.upsert_settlement_price_rows("XAU_YAHOO_DAILY_CLOSE", [
        {"date": "2025-06-02", "price": 3300.0, "session": "daily"},
        {"date": "2025-06-06", "price": 3400.0, "session": "daily"},
    ])


def _lens_item(**kw):
    f = dict(description="lens piece", metal="silver", form="bar", unit_weight_oz=1.0,
             count=1, purchase_price=100.0, purchase_date="2025-06-07")  # a Saturday
    f.update(kw)
    return stack.create_item(f)


def test_spot_columns_exist_and_survive_put(tmp_stack_db, tmp_db):
    item_id = _lens_item()
    stack.set_item_spots([item_id], {"gold_spot_at_purchase": 3500, "silver_spot_at_purchase": 40})
    stack.update_item(item_id, {"description": "renamed", "metal": "silver", "form": "bar"})
    item = stack.get_item(item_id)
    assert item["gold_spot_at_purchase"] == 3500 and item["gold_spot_source"] == "manual"


def test_create_with_spots_is_captured_with_todays_price_date(tmp_stack_db, tmp_db):
    item_id = _lens_item(gold_spot_at_purchase=3646.0, silver_spot_at_purchase=42.43)
    item = stack.get_item(item_id)
    assert item["silver_spot_source"] == "captured"
    assert item["silver_spot_price_date"] is not None


def test_create_with_bad_spot_inserts_nothing(tmp_stack_db, tmp_db):
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _lens_item(gold_spot_at_purchase=-5)
    assert stack.list_items() == []


def test_backfill_uses_prior_close_and_records_date_used(tmp_stack_db, tmp_db):
    _seed_lens_closes()
    item_id = _lens_item()  # purchased Saturday 2025-06-07 -> Friday's close
    result = stack.backfill_purchase_spots()
    item = stack.get_item(item_id)
    assert item["silver_spot_at_purchase"] == 33.0
    assert item["silver_spot_source"] == "daily_close"
    assert item["silver_spot_price_date"] == "2025-06-06"
    assert item["gold_spot_at_purchase"] == 3400.0
    assert result["filled"] == 2


def test_backfill_never_overwrites_captured_or_manual(tmp_stack_db, tmp_db):
    _seed_lens_closes()
    cap = _lens_item(silver_spot_at_purchase=41.0)
    man = _lens_item()
    stack.set_item_spots([man], {"gold_spot_at_purchase": 3999.0})
    stack.backfill_purchase_spots()
    assert stack.get_item(cap)["silver_spot_at_purchase"] == 41.0
    assert stack.get_item(cap)["silver_spot_source"] == "captured"
    assert stack.get_item(man)["gold_spot_at_purchase"] == 3999.0
    assert stack.get_item(man)["gold_spot_source"] == "manual"
    assert stack.get_item(man)["silver_spot_at_purchase"] == 33.0  # blank one still filled


def test_backfill_leaves_blank_without_date_or_prior_close(tmp_stack_db, tmp_db):
    _seed_lens_closes()
    undated = _lens_item(purchase_date=None)
    early = _lens_item(purchase_date="2025-05-01")  # before any seeded close
    result = stack.backfill_purchase_spots()
    assert stack.get_item(undated)["silver_spot_at_purchase"] is None
    assert stack.get_item(early)["gold_spot_at_purchase"] is None
    assert result["no_purchase_date"] == 1 and result["no_close_available"] == 2


def test_backfill_dry_run_writes_nothing(tmp_stack_db, tmp_db):
    _seed_lens_closes()
    item_id = _lens_item()
    result = stack.backfill_purchase_spots(dry_run=True)
    assert result["filled"] == 2 and result["dry_run"] is True
    assert stack.get_item(item_id)["silver_spot_at_purchase"] is None


# --- Stack Lens Stories #2-#4: the spec's invented fixture (section 5) -----

_LENS_SPOT = {"gold": 3646.0, "silver": 42.43}
_LENS_PIECES = [
    {"id": 1, "metal": "silver", "fine_oz": 10, "paid_usd": 1240, "gold_spot_at_purchase": 5300, "silver_spot_at_purchase": 114.0},
    {"id": 2, "metal": "silver", "fine_oz": 20, "paid_usd": 820, "gold_spot_at_purchase": 3350, "silver_spot_at_purchase": 36.5},
    {"id": 3, "metal": "gold", "fine_oz": 0.1, "paid_usd": 455, "gold_spot_at_purchase": 4050, "silver_spot_at_purchase": 49.0},
    {"id": 4, "metal": "silver", "fine_oz": 5, "paid_usd": 165, "gold_spot_at_purchase": None, "silver_spot_at_purchase": None},
]


def _lens_rows(lens, pieces=None):
    res = stack.compute_lens(pieces or _LENS_PIECES, _LENS_SPOT)
    return res, res["lenses"][lens]["rows"], res["lenses"][lens]["total"]


def test_lens_fixture_usd():
    res, rows, tot = _lens_rows("usd")
    assert round(res["gsr"], 1) == 85.9
    exp = [(1240.00, 424.30, -65.8, "negative"), (820.00, 848.60, 3.5, "positive"),
           (455.00, 364.60, -19.9, "negative"), (165.00, 212.15, 28.6, "positive")]
    for r, (paid, melt, chg, col) in zip(rows, exp):
        assert round(r["paid"], 2) == paid and round(r["melt"], 2) == melt
        assert r["change_pct"] == chg and r["melt_color"] == col
    assert (round(tot["paid"], 2), round(tot["melt"], 2), tot["change_pct"], tot["melt_color"]) == (2680.00, 1849.65, -31.0, "negative")
    assert (tot["pieces_with_paid"], tot["pieces_total"]) == (4, 4)


def test_lens_fixture_gold():
    _, rows, tot = _lens_rows("gold")
    a, b, c, d = rows
    assert (round(a["paid"], 4), round(a["melt"], 4), a["change_pct"], a["melt_color"]) == (0.2340, 0.1164, -50.3, "negative")
    assert (round(b["paid"], 4), round(b["melt"], 4), b["change_pct"], b["melt_color"]) == (0.2448, 0.2327, -4.9, "negative")
    assert (round(c["paid"], 4), round(c["melt"], 4), c["change_pct"], c["melt_color"]) == (0.1123, 0.1000, -11.0, None)  # own metal
    assert d["paid"] is None and d["change_pct"] is None and d["melt_color"] is None and round(d["melt"], 4) == 0.0582
    assert (round(tot["paid"], 4), round(tot["melt"], 4), tot["change_pct"], tot["melt_color"]) == (0.5911, 0.5073, -24.0, "negative")
    assert (tot["pieces_with_paid"], tot["pieces_total"]) == (3, 4)


def test_lens_fixture_silver_and_total_uses_matched_melt():
    _, rows, tot = _lens_rows("silver")
    a, b, c, d = rows
    assert (round(a["paid"], 2), round(a["melt"], 2), a["change_pct"], a["melt_color"]) == (10.88, 10.00, -8.1, None)  # own metal
    assert (round(b["paid"], 2), round(b["melt"], 2), b["change_pct"], b["melt_color"]) == (22.47, 20.00, -11.0, None)
    assert (round(c["paid"], 2), round(c["melt"], 2), c["change_pct"], c["melt_color"]) == (9.29, 8.59, -7.5, "negative")
    assert d["paid"] is None and d["melt"] == 5.0
    # Check 3: -9.5%, NOT +2.3% (all-pieces melt over the partial paid total)
    assert tot["change_pct"] == -9.5 and tot["melt_color"] == "negative"
    assert round(tot["paid"], 2) == 42.63 and round(tot["melt"], 2) == 43.59
    assert (tot["pieces_with_paid"], tot["pieces_total"]) == (3, 4)


def test_lens_silver_total_uncolored_when_comparison_is_all_silver():
    silver_only = [p for p in _LENS_PIECES if p["metal"] == "silver"]
    _, _, tot = _lens_rows("silver", silver_only)
    assert tot["melt_color"] is None


def test_lens_current_spot_moves_melt_not_paid():
    base = stack.compute_lens(_LENS_PIECES, _LENS_SPOT)["lenses"]["gold"]["rows"][0]
    moved = stack.compute_lens(_LENS_PIECES, {"gold": 3646.0, "silver": 60.0})["lenses"]["gold"]["rows"][0]
    assert moved["paid"] == base["paid"] and moved["melt"] != base["melt"]


def test_lens_missing_current_spot_is_null_not_zero():
    res = stack.compute_lens(_LENS_PIECES, {"gold": 3646.0, "silver": None})
    for r in res["lenses"]["usd"]["rows"][:2]:
        assert r["melt"] is None and r["change_pct"] is None
    assert res["gsr"] is None


def test_lens_zero_rounded_change_is_uncolored():
    # paid 42.434 vs melt 42.43 -> -0.009% -> rounds to 0.0 in a non-own lens
    p = [{"id": 1, "metal": "silver", "fine_oz": 1, "paid_usd": 42.434, "gold_spot_at_purchase": None, "silver_spot_at_purchase": None}]
    _, rows, tot = _lens_rows("usd", p)
    assert rows[0]["change_pct"] == 0.0
    assert rows[0]["melt_color"] is None and tot["melt_color"] is None


def test_lens_view_excludes_bimetallic_and_flags_daily_close(tmp_stack_db, tmp_db):
    _seed_lens_closes()
    stack.create_item(dict(description="b", metal="bimetallic", form="coin", silver_weight_oz=0.5, count=1,
                           purchase_date="2025-06-07", purchase_price=50.0))
    stack.create_item(dict(description="s", metal="silver", form="bar", unit_weight_oz=1.0, count=1,
                           purchase_date="2025-06-07", purchase_price=40.0))
    stack.backfill_purchase_spots()
    view = stack.lens_view()
    assert view["excluded"]["bimetallic"] == 1 and len(view["pieces"]) == 1
    assert view["lenses"]["gold"]["rows"][0]["approx"] is True
    assert view["lenses"]["usd"]["rows"][0]["approx"] is False


@pytest.mark.asyncio
async def test_lens_route(stack_client):
    resp = await stack_client.get("/api/stack/lens/db")
    assert resp.status_code == 200
    assert set(resp.json()["data"]["lenses"]) == {"usd", "gold", "silver"}


def test_lens_view_ids_filter_limits_pieces(tmp_stack_db, tmp_db):
    a = stack.create_item(dict(description="a", metal="silver", form="bar", unit_weight_oz=1.0, count=1, purchase_price=40.0))
    stack.create_item(dict(description="b", metal="silver", form="bar", unit_weight_oz=1.0, count=1, purchase_price=40.0))
    view = stack.lens_view({a})
    assert [p["id"] for p in view["pieces"]] == [a]
    assert view["lenses"]["usd"]["total"]["pieces_total"] == 1


def test_lens_paid_is_always_cash_with_purchase_gsr():
    """Price paid is shown in cash in EVERY lens, with the purchase-date GSR
    (gold spot / silver spot then) beside it; Change still uses the
    lens-denominated paid."""
    res = stack.compute_lens(_LENS_PIECES, _LENS_SPOT)
    for lens in ("usd", "gold", "silver"):
        rows = res["lenses"][lens]["rows"]
        assert [r["paid_usd"] for r in rows] == [1240, 820, 455, 165]
        assert round(rows[0]["gsr_at_purchase"], 1) == 46.5   # 5300 / 114
        assert round(rows[2]["gsr_at_purchase"], 1) == 82.7   # 4050 / 49
        assert rows[3]["gsr_at_purchase"] is None             # no spots -> no GSR, not a guess
        assert res["lenses"][lens]["total"]["paid_usd"] == 2680
        assert res["lenses"][lens]["total"]["pieces_with_paid_usd"] == 4
    assert res["lenses"]["silver"]["total"]["change_pct"] == -9.5  # unchanged


def test_lens_gsr_approx_when_either_spot_is_a_daily_close():
    p = [dict(_LENS_PIECES[0], gold_spot_source="captured", silver_spot_source="daily_close"),
         dict(_LENS_PIECES[1], gold_spot_source="manual", silver_spot_source="captured")]
    rows = stack.compute_lens(p, _LENS_SPOT)["lenses"]["usd"]["rows"]
    assert rows[0]["gsr_approx"] is True and rows[1]["gsr_approx"] is False


# --- Calculated premium paid (purchase-evaluator-spec.md Story #2) ----------


def test_calc_premium_paid_from_frozen_purchase_spot(tmp_stack_db):
    item_id = stack.create_item(_base_fields(silver_weight_oz=None, unit_weight_oz=1.0, count=10, purchase_price=360.0))
    stack.set_item_spots([item_id], {"silver_spot_at_purchase": 30.0})
    v = stack.compute_valuation(stack.get_item(item_id), _spot(silver=50.0))
    assert v["calc_premium_paid"] == pytest.approx(60.0)  # 360 − 10 × 30, current spot ignored
    assert v["calc_premium_pct"] == pytest.approx(20.0)
    assert v["calc_premium_approx"] is False


def test_calc_premium_paid_null_without_frozen_spot_or_price(tmp_stack_db):
    no_spot = stack.get_item(stack.create_item(_base_fields()))
    assert stack.compute_valuation(no_spot, _spot(silver=30.0))["calc_premium_paid"] is None
    item_id = stack.create_item(_base_fields(purchase_price=None))
    stack.set_item_spots([item_id], {"silver_spot_at_purchase": 30.0})
    assert stack.compute_valuation(stack.get_item(item_id), _spot(silver=30.0))["calc_premium_paid"] is None


def test_calc_premium_paid_ignores_hand_entered_column(tmp_stack_db):
    item_id = stack.create_item(_base_fields(premium_paid=999.0, purchase_price=35.0))
    stack.set_item_spots([item_id], {"silver_spot_at_purchase": 30.0})
    assert stack.compute_valuation(stack.get_item(item_id), _spot(silver=30.0))["calc_premium_paid"] == pytest.approx(5.0)


def test_calc_premium_paid_bimetallic_needs_both_spots(tmp_stack_db):
    item_id = stack.create_item(_base_fields(metal="bimetallic", silver_weight_oz=1.0, gold_weight_oz=0.1, purchase_price=400.0))
    stack.set_item_spots([item_id], {"silver_spot_at_purchase": 30.0})
    assert stack.compute_valuation(stack.get_item(item_id), _spot())["calc_premium_paid"] is None
    stack.set_item_spots([item_id], {"gold_spot_at_purchase": 3000.0})
    assert stack.compute_valuation(stack.get_item(item_id), _spot())["calc_premium_paid"] == pytest.approx(400 - 30 - 300)


def test_calc_premium_marked_approx_for_daily_close_spot(tmp_stack_db):
    item_id = stack.create_item(_base_fields(purchase_price=35.0))
    stack.set_item_spots([item_id], {"silver_spot_at_purchase": 30.0, "silver_spot_source": "daily_close"})
    assert stack.compute_valuation(stack.get_item(item_id), _spot())["calc_premium_approx"] is True
