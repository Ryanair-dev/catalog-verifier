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


@pytest.mark.parametrize("sc_upc", ["808460261531", "00808460261531", "0808460261531"])
def test_same_upc_still_matches_with_any_zero_padding(sc_upc):
    r, = _run([_row("ODDNAME", sc_upc)], "808460261531")
    assert (r.main, r.main_on_sc) == ("ODDNAME", True)


@pytest.mark.parametrize("sc_upc", ["", "0", "000000000000", "N/A"])
def test_cpg_never_matches_by_item_id_but_warns_when_sellercloud_has_no_upc(sc_upc):
    r, = _run([_row("BRFB503", sc_upc)], "199562063988")
    assert (r.main, r.main_on_sc) == ("BRF063988", False)
    assert r.note == "Possible duplicate: BRFB503 on SellerCloud has the same Item ID and no UPC"


def test_cpg_row_without_a_upc_falls_back_to_item_id():
    r, = _run([_row("BRF261531", "808460261531")], "")
    assert r.main == "BRF261531"


def test_medical_matches_by_mpn_only():
    r, = _run([_row("BRFB503", "808460261531")], "199562063988", create_by="MPN")
    assert (r.main, r.main_on_sc) == ("BRFB503", True)
    r, = _run([_row("BRFX9", "199562063988", mpn="X9")], "199562063988", create_by="MPN")
    assert (r.main, r.main_on_sc) == ("BRFB503", False)
    assert r.note == "Possible duplicate: BRFX9 on SellerCloud has the same UPC"


def test_medical_mpn_of_another_brand_does_not_match():
    r, = _run([_row("EMOB503", "", brand="Other Co")], "199562063988", create_by="MPN")
    assert r.main_on_sc is False and r.note == ""


def test_medical_row_without_an_mpn_falls_back_to_upc():
    r, = _run([_row("ODD", "199562063988")], "199562063988", mpn="", create_by="MPN")
    assert r.main == "ODD"


def test_name_taken_by_another_upc_is_flagged():
    r, = _run([_row("BRF063988", "808460063988", mpn="X")], "199562063988")
    assert "different product on SellerCloud" in r.note
    a, b = _run([], "808460063988", "199562063988")
    assert "also used by UPC 808460063988" in b.note and "also used" not in a.note
