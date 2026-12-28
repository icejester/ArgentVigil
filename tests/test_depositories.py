"""Stock & Flow Story #3: depository reference seed + dossier."""
from backend import collector, db, depositories, vault_flow
from tests.test_vault_flow import _raw


def test_base_name_strips_enhanced_delivery_variant():
    assert depositories.base_name("BRINK'S, INC.- ENHANCED DELIVERY (400 OZ AND ELIGIBLE BRANDS)") == "BRINK'S, INC."
    assert depositories.base_name("HSBC BANK, USA") == "HSBC BANK, USA"
    assert depositories.variant_of("JP MORGAN CHASE BANK NA - ENHANCED DELIVERY (400 OZ AND ELIGIBLE BRANDS)") == "enhanced_delivery"


def test_seed_loads_and_every_event_is_tagged(tmp_db):
    seed = depositories.persist_seed()
    ref = db.get_comex_depository_reference()
    assert len(ref["depositories"]) == len(seed["depositories"]) >= 12
    assert all(e["confidence"] in {"documented", "reported", "unverified"} for e in ref["events"])
    # the tunnel claim must stay labelled unverified, never fact
    tunnel = [e for e in ref["events"] if "tunnel" in e["title"].lower()]
    assert tunnel and all(e["confidence"] == "unverified" for e in tunnel)
    # NULL, not [], for unknown approvals
    asahi = next(d for d in ref["depositories"] if d["depository_name"] == "ASAHI DEPOSITORY LLC")
    assert asahi["metals_approved"] is None


def test_seed_names_match_names_in_real_vault_data():
    """Names must join to what metalcharts actually prints (checked 2026-12-03)."""
    seed = depositories.load_seed()
    names = {d["depository_name"] for d in seed["depositories"]}
    for printed in ["ASAHI DEPOSITORY LLC", "BRINK'S, INC.", "DELAWARE DEPOSITORY", "HSBC BANK, USA",
                    "JP MORGAN CHASE BANK NA", "MANFRA, TORDELLA & BROOKES, LLC", "STONEX PRECIOUS METALS LLC"]:
        assert printed in names


def test_dossier_multi_facility_caveat_and_variants(tmp_db):
    day = "2026-12-02"
    rows = [
        {"date": day, "depository": "BRINK'S, INC.", "registered": 10.0, "eligible": 30.0, "total": 40.0,
         "prev_registered": 10.0, "prev_eligible": 30.0, "prev_total": 40.0},
        {"date": day, "depository": "BRINK'S, INC.- ENHANCED DELIVERY (400 OZ AND ELIGIBLE BRANDS)",
         "registered": 5.0, "eligible": 5.0, "total": 10.0, "prev_registered": 5.0, "prev_eligible": 5.0, "prev_total": 10.0},
        {"date": day, "depository": "HSBC BANK, USA", "registered": 0.0, "eligible": 60.0, "total": 60.0,
         "prev_registered": 0.0, "prev_eligible": 60.0, "prev_total": 60.0},
    ]
    db.upsert_gold_depository_rows(rows)
    d = depositories.dossier("XAU", "BRINK'S, INC.- ENHANCED DELIVERY (400 OZ AND ELIGIBLE BRANDS)")
    assert d["multi_facility"] and "more than one approved site" in d["inventory_scope_note"]
    assert d["today"]["total"] == 50.0 and d["today"]["rank"] == 2 and d["today"]["of"] == 2
    assert round(d["today"]["share_of_comex_total"], 3) == 0.455
    assert {v["variant"] for v in d["today"]["variants"]} == {"standard", "enhanced_delivery"}
    assert depositories.dossier("XAU", "NOPE") is None


async def test_routes(client, tmp_db):
    r = await client.get("/api/v1/depositories/db")   # self-seeds
    assert r.status_code == 200 and r.json()["data"]["depositories"]
    ok = await client.get("/api/v1/depositories/db/dossier", params={"depository": "HSBC BANK, USA", "metal": "XAG"})
    assert ok.status_code == 200
    assert (await client.get("/api/v1/depositories/db/dossier", params={"depository": "NOPE"})).status_code == 404
