"""Stock & Flow Story #6: implied lease rate (derived, never persisted)."""
from backend import db, lease_rate


def test_months_between_parses_symbols():
    assert lease_rate.months_between("SIH27.CMX", "SIK27.CMX") == 2
    assert lease_rate.months_between("SIZ26.CMX", "SIG27.CMX") == 2
    assert lease_rate.months_between("SIZ26.CMX", "SIH26.CMX") is None   # next must be later
    assert lease_rate.months_between(None, "SIH27.CMX") is None


def _curve(metal, d, f, n, fp, np_):
    with db.get_conn() as c:
        c.execute("""INSERT INTO futures_curve_spread (metal,date,front_month_symbol,front_month_price,
                     next_month_symbol,next_month_price,curve_spread_pct) VALUES (?,?,?,?,?,?,?)""",
                  (metal, d, f, fp, n, np_, (np_ / fp - 1) if fp and np_ else None))


def test_implied_lease_math_and_nulls(tmp_db):
    with db.get_conn() as c:
        c.execute("INSERT OR REPLACE INTO fred_observations (series_id,date,value) VALUES ('SOFR','2026-11-30',4.0)")
    _curve("XAG", "2026-12-01", "SIZ26.CMX", "SIG27.CMX", 100.0, 100.5)   # 0.5% over 2 months => 3.0% annualized
    _curve("XAG", "2026-12-02", "SIZ26.CMX", "SIG27.CMX", None, 100.5)    # no front price
    _curve("XAG", "2027-01-15", "SIG27.CMX", "SIH27.CMX", 100.0, 100.2)   # SOFR 46 days stale
    out = lease_rate.compute_implied_lease("XAG")
    r1, r2, r3 = out["rows"]
    assert round(r1["carry_annualized_pct"], 6) == 3.0
    assert round(r1["implied_lease_pct"], 6) == 1.0
    assert r2["implied_lease_pct"] is None and r2["carry_annualized_pct"] is None
    assert r3["sofr_pct"] is None and r3["implied_lease_pct"] is None
    assert "SOFR" in out["formula"]


async def test_route(client, tmp_db):
    r = await client.get("/api/v1/implied-lease/db?metal=XAU")
    assert r.status_code == 200 and r.json()["data"]["rows"] == []
    assert (await client.get("/api/v1/implied-lease/db?metal=zz")).status_code == 400
