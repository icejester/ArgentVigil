"""Stock & Flow Story #5: SLV ounces-in-trust page parse + persistence."""
import httpx
import pytest
import respx

from backend import collector, db

# Mirrors the real page's markup (checked 2026-12-03): HTML-escaped JSON blocks
# plus a data-id span for shares outstanding.
PAGE = (
    '..{&quot;ounces&quot;:{&quot;visible&quot;:true,&quot;label&quot;:&quot;Ounces in Trust&quot;,'
    '&quot;formattedValue&quot;:&quot;502,918,441.70&quot;,&quot;sortOrder&quot;:49,&quot;prefix&quot;:null,'
    '&quot;infoBubble&quot;:&quot;&quot;,&quot;formattedAsOfDate&quot;:&quot;Dec 02, 2026&quot;,&quot;name&quot;:&quot;ounces&quot;}'
    ',&quot;tonnes&quot;:{&quot;visible&quot;:true,&quot;label&quot;:&quot;Tonnes in Trust&quot;,'
    '&quot;formattedValue&quot;:&quot;15,642.51&quot;,&quot;sortOrder&quot;:48,&quot;prefix&quot;:null,'
    '&quot;infoBubble&quot;:&quot;x&quot;,&quot;formattedAsOfDate&quot;:&quot;Dec 02, 2026&quot;,&quot;name&quot;:&quot;tonnes&quot;}..'
    '<span data-id="keyFundFacts-sharesOutstanding-data" webqc-datapoint="keyFundFacts-sharesOutstanding">557,400,000</span>'
)


def test_parse_slv_page():
    row = collector.parse_slv_page(PAGE)
    assert row == {"as_of_date": "2026-12-02", "ounces": 502918441.70,
                   "tonnes": 15642.51, "shares_outstanding": 557400000.0}


def test_parse_rejects_missing_and_implausible():
    with pytest.raises(ValueError):
        collector.parse_slv_page("<html>redesigned page</html>")
    with pytest.raises(ValueError):
        collector.parse_slv_page(PAGE.replace("502,918,441.70", "5,029"))


async def test_fetch_persists_by_page_date_and_upserts(tmp_db, upstream_client):
    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r"https://www\.ishares\.com/.*").mock(return_value=httpx.Response(200, text=PAGE))
        await collector._fetch_and_persist_slv()
        await collector._fetch_and_persist_slv()
    rows = db.get_slv_history()
    assert len(rows) == 1 and rows[0]["as_of_date"] == "2026-12-02"


async def test_route(client, tmp_db):
    db.upsert_slv_row({"as_of_date": "2026-12-02", "ounces": 1.0, "tonnes": 1.0, "shares_outstanding": None})
    r = await client.get("/api/v1/slv/db")
    assert r.json()["data"][0]["shares_outstanding"] is None
