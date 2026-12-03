"""Stock & Flow Story #7: LBMA London vault holdings workbook parse."""
import io
import zipfile

import pytest

from backend import collector, db

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _xlsx(rows):
    """Minimal workbook in the real file's shape: shared strings + sheet1."""
    strings = ["London Vault Holdings Data", "Month End"] + [r[0] for r in rows]
    sst = "".join(f"<si><t>{s}</t></si>" for s in strings)
    body = '<row r="1"><c r="A1" t="s"><v>0</v></c></row><row r="2"><c r="A2" t="s"><v>1</v></c></row>'
    for i, (m, g, s) in enumerate(rows):
        r = 4 + i
        body += (f'<row r="{r}"><c r="A{r}" t="s"><v>{2 + i}</v></c>'
                 + (f'<c r="B{r}"><v>{g}</v></c>' if g is not None else '<c r="B%d"/>' % r)
                 + (f'<c r="C{r}"><v>{s}</v></c>' if s is not None else '')
                 + "</row>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst {NS}>{sst}</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {NS}><sheetData>{body}</sheetData></worksheet>")
    return buf.getvalue()


def test_parse_converts_thousands_and_skips_headers():
    rows = collector.parse_lbma_vault_xlsx(_xlsx([("2026-10", 316682, 928810.5), ("2026-09", 315756, 931898)]))
    assert rows[0] == {"month": "2026-10", "gold_oz": 316682000.0, "silver_oz": 928810500.0}
    assert len(rows) == 2


def test_missing_cell_is_null_not_zero():
    rows = collector.parse_lbma_vault_xlsx(_xlsx([("2026-10", None, 5)]))
    assert rows[0]["gold_oz"] is None and rows[0]["silver_oz"] == 5000.0


def test_no_month_rows_raises():
    with pytest.raises(ValueError):
        collector.parse_lbma_vault_xlsx(_xlsx([]))


def test_upsert_restates_month(tmp_db):
    db.upsert_lbma_vault_rows([{"month": "2026-10", "gold_oz": 1.0, "silver_oz": 2.0}])
    db.upsert_lbma_vault_rows([{"month": "2026-10", "gold_oz": 1.0, "silver_oz": 3.0}])
    assert db.get_lbma_vault_history() == [{"month": "2026-10", "gold_oz": 1.0, "silver_oz": 3.0}]


async def test_route(client, tmp_db):
    assert (await client.get("/api/v1/lbma-vault/db")).json()["data"] == []
