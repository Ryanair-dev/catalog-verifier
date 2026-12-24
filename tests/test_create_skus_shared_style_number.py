"""Create SKUs: an Item ID shared by every colour/size must not merge different UPCs.

Bug (2026-12-24, user): UPC 199562063988 (CozyChic Throw, Moonlight, Item ID B503) was
called "already on SellerCloud" as BRF261531, another colour with the same Item ID, so
31 of 59 products in one export became -FBA2, -FBA3... of the wrong main.
"""
import pytest

from services import create_po as cp
from services.sellercloud.catalog_index import build_from_rows


def _row(sku, upc, mpn="B503", brand="Barefoot Dreams"):
    return {"ProductID": sku, "UPC": upc, "ManufacturerSKU": mpn, "ASIN": "", "BrandName": brand,
            "ShadowOf": "", "FulfilledBy": "Merchant", "Status": "Active", "ProductName": sku}


def _run(catalog, *upcs, mpn="B503", create_by="UPC"):
    items = [{"_id": i, "brand": "Barefoot Dreams", "upc": u, "mpn": mpn, "asin": f"B0{i:08d}", "pack_qty": 1}
             for i, u in enumerate(upcs)]
    info = {"Barefoot Dreams": cp.BrandInfo("Barefoot Dreams", "existing", "BD Inc", "BRF", False, 1)}
    return cp.derive_rows(items, config={"create_by": create_by, "brand_mode": "column"},
                          index=build_from_rows(catalog), brands=info)


def test_other_colour_with_same_item_id_is_a_new_product():
    a, b = _run([_row("BRF261531", "808460261531")], "199562063988", "199562063971")
    assert [(r.main, r.main_on_sc, r.fba) for r in (a, b)] == [
        ("BRF063988", False, "BRF063988-FBA"), ("BRF063971", False, "BRF063971-FBA")]


@pytest.mark.parametrize("sc_upc", ["808460261531", "00808460261531", "0808460261531", "10808460261538"])
def test_same_upc_still_matches_in_any_format(sc_upc):
    r, = _run([_row("ODDNAME", sc_upc)], "808460261531")
    assert (r.main, r.main_on_sc) == ("ODDNAME", True)


@pytest.mark.parametrize("sc_upc", ["", "0", "000000000000", "N/A"])
def test_item_id_still_matches_when_sellercloud_has_no_real_upc(sc_upc):
    r, = _run([_row("BRFB503", sc_upc)], "199562063988")
    assert (r.main, r.main_on_sc) == ("BRFB503", True)


def test_item_id_still_matches_when_the_file_has_no_upc():
    r, = _run([_row("BRF261531", "808460261531")], "")
    assert r.main == "BRF261531"


def test_created_by_mpn_is_unchanged():
    r, = _run([_row("BRFB503", "808460261531")], "199562063988", create_by="MPN")
    assert (r.main, r.main_on_sc) == ("BRFB503", True)


def test_name_taken_by_another_upc_is_flagged():
    r, = _run([_row("BRF063988", "808460063988", mpn="X")], "199562063988")
    assert "different product on SellerCloud" in r.note
    a, b = _run([], "808460063988", "199562063988")
    assert "also used by UPC 808460063988" in b.note and "also used" not in a.note
