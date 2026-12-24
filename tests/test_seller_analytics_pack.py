"""Seller Analytics: the pack saved on the Price Desk wins over Keepa's packageQuantity."""
import io
import os
import sys

import pytest
from openpyxl import load_workbook

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import seller_analytics as sa  # noqa: E402

SAVED, UNSAVED, NEITHER = "B000068XM7", "B000000012", "B000000001"


@pytest.mark.skipif(not os.path.exists(sa._TEMPLATE), reason="template workbook is not in git")
def test_saved_pack_wins_then_keepa_then_one(monkeypatch):
    asins = [SAVED, UNSAVED, NEITHER]
    monkeypatch.setattr(sa.keepa_api, "seller_asins", lambda s: {"asins": asins, "seller_name": "T"})
    monkeypatch.setattr(sa.keepa_api, "fetch_products", lambda a, **k: {
        SAVED: {"package_qty": 12, "current_buybox_usd": 20.0},
        UNSAVED: {"package_qty": 12, "current_buybox_usd": 20.0},
        NEITHER: {"current_buybox_usd": 20.0}})
    for name in ("_sku_data_by_asin", "_fba_total_by_asin", "_fba_inbound_by_asin",
                 "_sellersnap_30d_by_asin", "_last_po_by_sku"):
        monkeypatch.setattr(sa, name, lambda *a, **k: {})
    monkeypatch.setattr(sa, "_amz_pack_by_asin", lambda: {SAVED: 1})
    monkeypatch.setattr(sa.database, "get_setting", lambda key, default=None: default)

    blob, _ = sa.build_seller_template_xlsx("A1", 30.0, live=False)
    rows = {}
    for ws in load_workbook(io.BytesIO(blob)).worksheets:
        header = [c.value for c in ws[1]]
        if "amz pack" in header and "ASIN" in header:
            a, p, c = (header.index(h) for h in ("ASIN", "amz pack", "Product Cost"))
            rows = {r[a]: (r[p], r[c]) for r in ws.iter_rows(min_row=2, values_only=True) if r[a]}
            break
    assert {k: v[0] for k, v in rows.items()} == {SAVED: 1, UNSAVED: 12, NEITHER: 1}
    # target unit cost is per unit, so the pack of 12 is 12x lower
    assert abs(rows[SAVED][1] - rows[UNSAVED][1] * 12) < 0.01
