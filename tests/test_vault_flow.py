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


def _seed_flow(metal, date, adj_reg, wd_elig=0.0, rec=0.0):
    raw = _raw(date=date)
    raw["flows"]["registered"].update(adjustment=adj_reg)
    raw["flows"]["eligible"].update(withdrawn=wd_elig, adjustment=-adj_reg)
    raw["flows"]["total"].update(withdrawn=wd_elig, received=rec)
    db.upsert_vault_flow_rows(collector._vault_flow_rows(metal, [raw]))


def test_system_flow_sums_and_rolling_windows(tmp_db):
    for i in range(1, 6):
        _seed_flow("XAG", f"2026-12-0{i}", adj_reg=-100.0 if i % 2 else 50.0, wd_elig=10.0)
    db.upsert_delivery_rows([{"date": "2026-12-02", "type": "ytd", "daily_issued": 3, "daily_stopped": 3}])
    from backend import vault_flow as vf
    out = vf.compute_system_flow("XAG")
    assert len(out["vault_flow"]) == 5
    d = out["vault_flow"][0]
    assert d["reg_to_elig_oz"] == 100.0 and d["withdrawn_oz"] == 10.0
    assert out["vault_flow"][1]["elig_to_reg_oz"] == 50.0
    assert out["vault_flow"][3]["net_physical_5d_oz"] is None   # <5 real days: not a 5-day sum
    assert out["vault_flow"][4]["net_physical_5d_oz"] == -50.0
    assert out["delivery_stopped"] == [{"date": "2026-12-02", "stopped_contracts": 3, "stopped_oz": 15000}]


def test_delivery_month_pressure_null_conversions_before_coverage(tmp_db):
    db.upsert_delivery_rows([
        {"date": "2026-11-10", "type": "ytd", "daily_issued": 2, "daily_stopped": 2},
        {"date": "2026-12-01", "type": "ytd", "daily_issued": 4, "daily_stopped": 4},
        {"date": "2026-12-02", "type": "ytd", "daily_issued": 6, "daily_stopped": 6},
    ])
    db.upsert_aggregate_rows([
        {"date": "2026-11-30", "total": 10.0, "registered": 6.0, "eligible": 4.0, "reg_eligible_ratio": 1.5},
        {"date": "2026-12-02", "total": 10.0, "registered": 5.0, "eligible": 5.0, "reg_eligible_ratio": 1.0},
    ])
    _seed_flow("XAG", "2026-12-02", adj_reg=70.0)
    from backend import vault_flow as vf
    res = vf.compute_delivery_month_pressure("XAG")
    nov, dec = res["months"]
    assert nov["elig_to_reg_conversions_oz"] is None and not nov["conversions_coverage_complete"]
    assert dec["cumulative_stopped_oz"] == 50_000
    assert dec["registered_at_month_start_oz"] == 6.0
    assert dec["registered_latest_oz"] == 5.0 and dec["eligible_latest_oz"] == 5.0
    assert dec["conversions_coverage_complete"] is False   # flow starts 12-02, after month start
    assert dec["elig_to_reg_conversions_oz"] is None


async def test_system_routes(client, tmp_db):
    assert (await client.get("/api/v1/vault-flow/db/system?metal=XAU")).status_code == 200
    assert (await client.get("/api/v1/vault-flow/db/delivery-month?metal=XAG")).json()["data"]["months"] == []
    assert (await client.get("/api/v1/vault-flow/db/system?metal=bad")).status_code == 400


def _snap(date, dep, reg, elig, preg, pelig):
    return {"date": date, "depository": dep, "registered": reg, "eligible": elig, "total": reg + elig,
            "prev_registered": preg, "prev_eligible": pelig, "prev_total": preg + pelig}


def test_derived_history_from_snapshots(tmp_db):
    db.upsert_depository_rows([
        _snap("2026-07-01", "V", 10.0, 90.0, 10.0, 90.0),       # flat
        _snap("2026-07-02", "V", 10.0, 70.0, 10.0, 90.0),       # eligible out 20
        _snap("2026-07-03", "V", 25.0, 55.0, 10.0, 70.0),       # pure relabel: total flat, reg +15
        _snap("2026-07-04", "V", 30.0, 40.0, 25.0, 55.0),       # total -10, reg +5 -> ambiguous
        _snap("2026-07-05", "V", 5.0, 40.0, 30.0, 40.0),        # reg -25, total -25 -> physical out
    ])
    rows = {r["report_date"]: r for r in vault_flow.derive_rows_from_snapshots("XAG")}
    assert rows["2026-07-01"]["movement"] == "flat"
    assert rows["2026-07-02"]["movement"] == "out" and rows["2026-07-02"]["physical_net_oz"] == -20
    r3 = rows["2026-07-03"]
    assert r3["movement"] == "relabel" and r3["reg_adjustment"] == 15 and r3["physical_net_oz"] == 0
    r4 = rows["2026-07-04"]
    assert r4["movement"] == "mixed" and r4["reg_adjustment"] is None and r4["physical_net_oz"] == -10
    assert all(r["derived"] and r["reconciles"] is None for r in rows.values())
    # real line items are never overridden
    only_new = vault_flow.derive_rows_from_snapshots("XAG", exclude={("2026-07-02", "V")})
    assert "2026-07-02" not in {r["report_date"] for r in only_new}


def test_system_flow_includes_derived_days(tmp_db):
    db.upsert_depository_rows([
        _snap("2026-07-01", "V", 10.0, 30.0, 10.0, 30.0),
        _snap("2026-07-02", "V", 10.0, 10.0, 10.0, 30.0),   # total -20: derived out, side unknown
        _snap("2026-07-03", "V", 10.0, 15.0, 10.0, 10.0),   # total +5: derived in
    ])
    out = vault_flow.compute_system_flow("XAG")
    by = {d["report_date"]: d for d in out["vault_flow"]}
    assert by["2026-07-02"]["withdrawn_unsplit_oz"] == 20 and by["2026-07-02"]["derived_vaults"] == 1
    assert by["2026-07-02"]["net_physical_oz"] == -20
    assert by["2026-07-03"]["received_oz"] == 5
    assert out["line_items_start"] is None
