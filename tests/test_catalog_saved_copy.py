"""SellerCloud catalog: usable right after a restart, but exports only from live data."""
import threading
import time

import pytest

from routers import create_po as r
from services import azure_sql as az

BASE = {k: "" for k in ("ProductID", "UPC", "ManufacturerSKU", "ManufacturerName", "BrandName", "ASIN",
                        "ShadowOf", "QtyPerCase", "CostPerCase", "FulfilledBy", "ProductGroupName",
                        "ProductName", "_purchaser", "_sourcer")}


def _row(sku, upc, asin=""):
    return {**BASE, "ProductID": sku, "UPC": upc, "ASIN": asin, "BrandName": "Acme",
            "ManufacturerName": "Acme Inc", "CompanyName": "Ford Medical, LLC", "Status": "Active"}


OLD = [_row("ACM000001", "000000000001")]
NEW = OLD + [_row("ACM222222", "812345222222")]


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(az, "_SAVED_PATH", tmp_path / "data" / "cat.json.gz")
    monkeypatch.setattr(az, "_saved_tried", False)
    monkeypatch.setattr(az, "_CACHE", {"at": 0.0, "rows": None, "live": False})
    monkeypatch.setattr(az, "_last_refresh", {"at": None, "rows": None, "error": None})
    monkeypatch.setattr(az, "is_configured", lambda: True)
    monkeypatch.setattr(az, "refresh_in_background", lambda: None)
    monkeypatch.setattr(r, "_ai_manufacturer", lambda b: "")
    monkeypatch.setattr(r.sku_exports, "record", lambda **k: None)
    monkeypatch.setattr(r.cp, "save_brand_reference", lambda *a, **k: None)


def _go_live(rows):
    az._CACHE.update(rows=rows, at=time.time(), live=True)


def test_saved_copy_round_trips_and_is_opt_in(monkeypatch):
    az._save_rows(OLD, time.time() - 3600)
    monkeypatch.setattr(az, "_pull_rows", lambda: NEW)
    rows, live, _ = az.fetch_rows_info(allow_saved=True)
    assert rows == OLD and live is False and az.is_warm() is False
    assert az.fetch_rows() == NEW          # everyone else waits for live rows


@pytest.mark.parametrize("bad", ["corrupt", "too_old", "missing"])
def test_unusable_saved_copy_falls_back_to_a_pull(monkeypatch, bad):
    if bad != "missing":
        az._save_rows(OLD, time.time() - (8 * 86400 if bad == "too_old" else 0))
    if bad == "corrupt":
        az._SAVED_PATH.write_bytes(b"not gzip")
    monkeypatch.setattr(az, "fetch_rows", lambda force=False: NEW)
    assert az.fetch_rows_info(allow_saved=True)[0] == NEW


def test_saved_copy_never_replaces_live_rows():
    az._save_rows(OLD, time.time())
    _go_live(NEW)
    az._load_saved()
    assert az._CACHE["rows"] is NEW


def test_empty_pull_does_not_overwrite_the_saved_copy():
    az._save_rows(OLD, time.time())
    before = az._SAVED_PATH.read_bytes()
    az._save_rows([], time.time())
    assert az._SAVED_PATH.read_bytes() == before


def test_no_pull_between_hourly_refreshes_but_old_data_is_not_served_forever(monkeypatch):
    calls = []
    monkeypatch.setattr(az, "_pull_rows", lambda: calls.append(1) or NEW)
    az._CACHE.update(rows=OLD, at=time.time() - 45 * 60, live=True)
    assert az.fetch_rows() == OLD and not calls
    az._CACHE["at"] = time.time() - 4 * 3600
    assert not az.is_live()
    assert az.fetch_rows() == NEW and calls == [1]


def test_concurrent_cold_callers_share_one_pull(monkeypatch):
    calls = []

    def pull():
        calls.append(1)
        time.sleep(0.2)
        _go_live(NEW)
        return NEW
    monkeypatch.setattr(az, "_pull_rows", pull)
    ts = [threading.Thread(target=az.fetch_rows) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert calls == [1]


def _reviewed_session(upc):
    az._save_rows(OLD, time.time() - 3600)
    r._SESS["t"] = {"rows": [{"UPC": upc, "ASIN": "B0TEST0001", "Name": "Acme Widget"}]}
    return r.generate({"token": "t", "col_map": {"UPC": "upc", "ASIN": "asin", "Name": "name"},
                       "single_brand": "Acme", "single_prefix": "ACM", "single_mfr": "Acme Inc"})


def test_export_waits_for_the_live_catalog():
    rev = _reviewed_session("812345333333")
    assert rev["groups"][0]["rows"][0]["main"]
    assert r.export({"token": "t", "clean_titles": False}) == {"waiting_for_catalog": True}


def test_export_goes_through_when_live_agrees_with_the_review():
    _reviewed_session("812345333333")
    _go_live(NEW)
    assert r.export({"token": "t", "clean_titles": False})["files"]


def test_export_stops_once_when_live_changes_the_review():
    rev = _reviewed_session("812345222222")          # created in SellerCloud after the save
    assert rev["groups"][0]["rows"][0]["main_on_sc"] is False
    _go_live(NEW)
    out = r.export({"token": "t", "clean_titles": False})
    assert out["catalog_changed"] and "files" not in out
    row = out["review"]["groups"][0]["rows"][0]
    assert row["main_on_sc"] is True and row["main"] == "ACM222222"
    assert "files" in r.export({"token": "t", "clean_titles": False})   # second click exports
