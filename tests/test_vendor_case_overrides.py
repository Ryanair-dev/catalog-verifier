"""Hand-confirmed case sizes: applied on import, price re-spread per each."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import vendor_offers as vo  # noqa: E402

UPC = "051131000148"


@pytest.mark.parametrize("cost,qty", [(39.95, 1), (39.95, None), (39.95 / 24, 24)])
def test_override_sets_case_and_per_each_cost(cost, qty):
    row = vo._apply_case_overrides("Cencora", [{"upc": UPC, "cost": cost, "qty_per_case": qty}])[0]
    assert row["qty_per_case"] == 24
    assert row["cost"] == pytest.approx(39.95 / 24)


def test_other_vendors_and_items_untouched():
    a, b = {"upc": UPC, "cost": 5.0, "qty_per_case": 1}, {"upc": "041388002040", "cost": 2.0, "qty_per_case": 6}
    assert vo._apply_case_overrides("BILO", [a]) == [a]
    assert vo._apply_case_overrides("Cencora", [b]) == [b]


def test_merge_batches_applies_it(monkeypatch):
    seen = []

    def fake_dedupe(rows, vname):
        seen.extend(rows)
        raise RuntimeError("stop before the database")

    monkeypatch.setattr(vo, "dedupe_offers", fake_dedupe)
    with pytest.raises(RuntimeError):
        vo.merge_batches("Cencora", [("2026-12-25", [{"upc": UPC, "cost": 39.95, "qty_per_case": 1}])])
    assert seen[0]["qty_per_case"] == 24
