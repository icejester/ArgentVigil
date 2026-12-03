"""Stock & Flow Story #1: vault line-item persistence, classification, route."""
from backend import collector, db, vault_flow


def _raw(dep="ASAHI DEPOSITORY LLC", **over):
    r = {
        "depository": dep, "date": "2026-12-02", "activityDate": "2026-12-01",
        "registered": 33244472.528, "eligible": 13353343.792, "total": 46597816.32,
        "flows": {
            "registered": {"previous": 35880419.858, "received": 0, "withdrawn": 0,
                           "netChange": 0, "adjustment": -2635947.33, "today": 33244472.528},
            "eligible": {"previous": 12431950.927, "received": 0, "withdrawn": 1714554.465,
                         "netChange": -1714554.465, "adjustment": 2635947.33, "today": 13353343.792},
            "total": {"previous": 48312370.785, "received": 0, "withdrawn": 1714554.465,
                      "netChange": -1714554.465, "adjustment": 0, "today": 46597816.32},
        },
    }
    r.update(over)
    return r


def test_rows_keyed_on_upstream_date_not_server_clock():
    rows = collector._depository_rows([_raw()])
    assert rows[0]["date"] == "2026-12-02"
    assert collector._depository_rows([_raw(date=None)]) == []
    assert collector._vault_flow_rows("XAG", [_raw(date=None)]) == []


def test_flow_rows_keep_activity_date_and_null_missing(tmp_db):
    rows = collector._vault_flow_rows("XAG", [_raw(), _raw(dep="X", flows=None)])
    assert rows[0]["activity_date"] == "2026-12-01"
    assert rows[0]["reg_adjustment"] == -2635947.33
    assert rows[0]["total_received"] == 0  # real zero stays zero
    assert rows[1]["reg_adjustment"] is None  # missing -> NULL, never 0


def test_upsert_idempotent_and_metal_scoped(tmp_db):
    db.upsert_vault_flow_rows(collector._vault_flow_rows("XAG", [_raw()]))
    db.upsert_vault_flow_rows(collector._vault_flow_rows("XAG", [_raw()]))
    db.upsert_vault_flow_rows(collector._vault_flow_rows("XAU", [_raw()]))
    assert len(db.get_vault_flow("XAG")) == 1
    assert len(db.get_vault_flow("XAU")) == 1
    assert db.get_vault_flow("XAG", since="2026-12-03") == []


def test_classify_relabel_vs_physical():
    row = collector._vault_flow_rows("XAG", [_raw()])[0]
    c = vault_flow.classify_row(row)
    assert c["movement"] == "mixed"          # 1.71M out AND a reg->elig relabel
    assert c["relabel_direction"] == "reg_to_elig"
    assert round(c["physical_net_oz"]) == -1714554
    assert c["reconciles"] is True

    jpm = _raw(dep="JPM")
    jpm["flows"] = {
        "registered": {"previous": 5, "received": 0, "withdrawn": 0, "netChange": 0, "adjustment": 0, "today": 5},
        "eligible": {"previous": 10, "received": 0, "withdrawn": 4, "netChange": -4, "adjustment": 0, "today": 6},
        "total": {"previous": 15, "received": 0, "withdrawn": 4, "netChange": -4, "adjustment": 0, "today": 11},
    }
    c = vault_flow.classify_row(collector._vault_flow_rows("XAG", [jpm])[0])
    assert c["movement"] == "out" and c["relabel_direction"] is None

    pure = _raw(dep="P")
    pure["flows"]["total"].update(withdrawn=0, netChange=0, today=48312370.785)
    pure["flows"]["total"]["previous"] = 48312370.785
    c = vault_flow.classify_row(collector._vault_flow_rows("XAG", [pure])[0])
    assert c["movement"] == "relabel"


def test_unreconciled_row_is_flagged_not_accepted():
    bad = _raw()
    bad["flows"]["total"]["today"] = 1.0
    c = vault_flow.classify_row(collector._vault_flow_rows("XAG", [bad])[0])
    assert c["reconciles"] is False


def test_missing_flows_is_unknown_not_flat():
    c = vault_flow.classify_row(collector._vault_flow_rows("XAG", [_raw(flows=None)])[0])
    assert c["movement"] is None and c["reconciles"] is None


async def test_route(client, tmp_db):
    db.upsert_vault_flow_rows(collector._vault_flow_rows("XAU", [_raw()]))
    r = await client.get("/api/v1/vault-flow/db?metal=XAU")
    assert r.status_code == 200
    assert r.json()["data"][0]["movement"] == "mixed"
    assert (await client.get("/api/v1/vault-flow/db?metal=XPT")).status_code == 400
