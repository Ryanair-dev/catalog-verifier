"""Run-creation guards (2026-11-30, run 270): a mapping from another file, and a UPC-only run with no UPCs,
are refused with a clear message instead of a run that ends instantly with nothing found.
Only rejection paths are exercised, so no run is created and nothing is searched."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import analytics
from services.analytics.file_validation import CatalogRejected
from services.analytics.parser import parse_source_rows

CSV = b"SAP Code,Item GTIN,Title\n10302158,,Always Discreet Boutique\n10299194,,Always Discreet Max\n"

app = FastAPI()
app.include_router(analytics.router, prefix="/api")
client = TestClient(app)


def _create(mapping: dict, methods: list[str]):
    return client.post("/api/analytics/runs", files={"catalog_file": ("pg.csv", CSV, "text/csv")}, data={
        "name": "guard test", "header_row": "0", "mapping": json.dumps(mapping),
        "search_methods": json.dumps(methods)})


def test_mapping_past_last_column_is_rejected():
    with pytest.raises(CatalogRejected, match="doesn't exist in this file"):
        parse_source_rows("pg.csv", CSV, 0, {"upc": "31", "itemid": "0", "title": "2"}, "")
    r = _create({"upc": "31", "itemid": "0", "title": "2", "brand": "64"}, ["UPC"])
    assert r.status_code == 400 and "map the columns again" in r.json()["detail"]


def test_upc_only_run_without_any_upc_is_rejected():
    r = _create({"upc": "1", "itemid": "0", "title": "2"}, ["UPC"])
    assert r.status_code == 400 and "none of the rows has a usable UPC" in r.json()["detail"]


def test_preview_reads_the_sheet_it_labels():
    """Workbook saved with the 2nd tab active: the preview must read and label the same sheet (the run reads it by name)."""
    import io
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.title = "Offer"
    wb.active.append(["SAP Code", "Item GTIN"])
    wb.active.append(["1", "037000695356"])
    plog = wb.create_sheet("PLOG")
    plog.append(["Category", "SAP Code", "AB Item Desc", "Other"])
    wb.active = 1                                    # PLOG is the active tab, like the P&G catalog
    buf = io.BytesIO(); wb.save(buf)
    r = client.post("/api/analytics/preview", files={"catalog_file": ("pg.xlsx", buf.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    j = r.json()
    assert j["active_sheet"] == "Offer" and j["rows"][0]["cells"][:2] == ["SAP Code", "Item GTIN"]
