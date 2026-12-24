"""Toolbox > Reorder Analytics: quantities must be right, since they become purchase orders."""
import io

import pytest
from openpyxl import load_workbook

from services import reorder_analytics as ra

MAINS = {"MKS1", "MKS2", "P&G9"}


def _plan(**k):
    return ra.plan(**{"d30": 30, "d90": 90, "profit90": 10, "stock": 0, "case": 12, "lead": 14, "hold": 45, **k})


def test_suggests_full_cases_for_lead_plus_hold():
    p = _plan(stock=10)                       # 1/day x 59 days - 10 = 49 -> 5 cases of 12
    assert (p["cases"], p["units"], p["status"]) == (5, 60, ra.ORDER_NOW)


def test_exact_need_is_not_rounded_up_a_case():
    assert _plan(stock=11)["cases"] == 4      # 48 units = exactly 4 cases


@pytest.mark.parametrize("stock,status", [(13, ra.ORDER_NOW), (14, ra.ORDER_SOON), (59, ra.OK), (180, ra.OK), (181, ra.OVERSTOCKED)])
def test_status_boundaries(stock, status):
    assert _plan(stock=stock)["status"] == status


def test_losing_money_and_no_sales_suggest_nothing():
    assert _plan(profit90=-1)["status"] == ra.LOSING and _plan(profit90=-1)["units"] == 0
    assert _plan(d30=0, d90=0)["status"] == ra.NO_SALES
    assert _plan(d30=-3, d90=-3)["status"] == ra.NO_SALES     # returns only


def test_rate_basis():
    assert _plan(d30=60, basis="30")["rate"] == 2 and _plan(d30=60, basis="90")["rate"] == 1
    assert _plan(d30=60)["rate"] == 1.5


def test_resolve_converts_packs_to_main_units():
    kits = {"MKS1_QY6": [("MKS1", 6.0)], "MKS1_QY288-FBA": [("MKS1", 2.0)], "SET-FBA": [("MKS1", 1.0), ("MKS2", 3.0)]}
    shadow = {"MKS1_QY6-FBA": "MKS1_QY6", "LOOP-A": "LOOP-B", "LOOP-B": "LOOP-A"}
    f = lambda s: ra.resolve(s, kits, shadow, MAINS)
    assert f("MKS1-FBA2") == [("MKS1", 1.0)]
    assert f("MKS1_QY6-FBA") == [("MKS1", 6.0)]
    assert f("MKS1_QY288-FBA") == [("MKS1", 2.0)]             # kit contents beat the name
    assert f("MKS2_QY4-FBATRB") == [("MKS2", 4.0)]
    assert f("SET-FBA") == [("MKS1", 1.0), ("MKS2", 3.0)]
    assert f("LOOP-A") == [] and f("OTHER-FBA") == []


@pytest.mark.parametrize("bad", ["", "M", "MKS%", "M_S", "X' OR 1=1--"])
def test_prefix_is_validated(bad):
    with pytest.raises(ValueError):
        ra.parse_scope("prefix", bad)


def test_scope_parsing():
    assert ra.parse_scope("prefix", " p&g ") == ("prefix", ["P&G"])
    assert ra.parse_scope("brand", "McKesson; McKesson Brand;") == ("brand", ["McKesson", "McKesson Brand"])


def _fake(monkeypatch, fba_error=False):
    base = dict(company="Ford Medical, LLC", brand="Acme", upc="1", mpn="1", qpc=12, on_order=0, physical=20,
                available=10, last_cost=2, vendor="V", purchaser="P", parent="")
    monkeypatch.setattr(ra, "_family", lambda m, v: [
        {**base, "sku": "MKS1", "name": "=HYPERLINK(1)"}, {**base, "sku": "MKS1_QY6-FBA", "name": "six"},
        {**base, "sku": "MKS2", "name": "idle", "available": 0, "physical": 0}])
    monkeypatch.setattr(ra, "_kits", lambda s: {"MKS1_QY6-FBA": [("MKS1", 6.0)]})
    monkeypatch.setattr(ra, "_sales", lambda m: {"MKS1": {"d30": 30, "fba30": 30, "d90": 90, "profit90": 5}})
    monkeypatch.setattr(ra, "_last_po_by_sku", lambda s: {})
    monkeypatch.setattr(ra, "_oldest_open_po", lambda s: {})

    def fba(s):
        if fba_error:
            raise RuntimeError("db down")
        return [{"sku": "MKS1_QY6-FBA", "usable": 2, "inbound": 1}], "2026-12-24"
    monkeypatch.setattr(ra, "_fba", fba)


def test_report_end_to_end(monkeypatch):
    _fake(monkeypatch)
    out = ra.run("prefix", "mks")
    assert out["sku_count"] == 1                              # MKS2: no stock, no sales
    r = out["rows"][0]
    assert (r["fba"], r["inbound"], r["stock"], r["units"]) == (12, 6, 22, 48)
    ws = load_workbook(io.BytesIO(out["blob"]))["Reorder"]
    assert ws["C2"].data_type == "s" and ws["C2"].value.startswith("'")   # product name can't run as a formula


def test_missing_stock_data_fails_instead_of_over_ordering(monkeypatch):
    _fake(monkeypatch, fba_error=True)
    with pytest.raises(RuntimeError):
        ra.run("prefix", "MKS")
