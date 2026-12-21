"""Create SKUs: a hand-edited replacement for a mismatched reused shadow must be exported.

Bug (2026-12-21, reported by a Create SKUs user): when an ASIN already had an FBA/FBM
shadow under a DIFFERENT main (an old prefix), the user renamed the shadow so it matches
the main, but the export contained neither the new nor the old SKU: `fba_on_sc` was true
whenever the ASIN had ANY existing shadow, so the edited (brand-new) SKU was treated as
"already on SellerCloud" and skipped in bulk / amz / kits files.
"""
from services import create_po as cp
from services.sellercloud.catalog_index import build_from_rows

ASIN = "B0TESTASIN"


def _index():
    return build_from_rows([
        # existing main under the CURRENT prefix
        {"ProductID": "NEW123456", "UPC": "000000123456", "ManufacturerSKU": "123456",
         "ASIN": ASIN, "BrandName": "Acme", "ShadowOf": "", "FulfilledBy": "Merchant",
         "ProductName": "Acme Widget (Each)", "Status": "Active"},
        # the ASIN's existing shadows sit under an OLD main stem -> mismatch
        {"ProductID": "OLD123456-FBA", "UPC": "000000123456", "ASIN": ASIN,
         "BrandName": "Acme", "ShadowOf": "", "FulfilledBy": "Amazon", "Status": "Active"},
        {"ProductID": "OLD123456-FBM", "UPC": "000000123456", "ASIN": ASIN,
         "BrandName": "Acme", "ShadowOf": "", "FulfilledBy": "Merchant", "Status": "Active"},
    ])


def _run(edits=None, pack=1):
    idx = _index()
    items = [{"_id": "r1", "upc": "000000123456", "mpn": "123456", "asin": ASIN,
              "brand": "Acme", "name": "Acme Widget", "pack_qty": pack}]
    brands = {"Acme": cp.BrandInfo("Acme", "in_catalog", "Acme Inc", "NEW", False, 1)}
    cfg = {"create_by": "UPC", "company": "Ford Medical", "brand_mode": "column",
           "create": {"main": True, "shadow": True, "kit": True}}
    res = cp.derive_rows(items, config=cfg, index=idx, brands=brands, edits=edits)
    return res[0], idx, cfg


def _sheet_values(files, prefix):
    import io
    from openpyxl import load_workbook
    for name, data in files:
        if name.startswith(prefix):
            ws = load_workbook(io.BytesIO(data)).worksheets[0]
            return [list(r) for r in ws.iter_rows(values_only=True)]
    return None


def test_unedited_reused_shadow_is_existing_and_flagged():
    r, _idx, _cfg = _run()
    assert r.main == "NEW123456" and r.main_on_sc
    assert r.fba == "OLD123456-FBA" and r.fba_on_sc
    assert r.fbm == "OLD123456-FBM" and r.fbm_on_sc
    assert r.fba_mismatch and r.fbm_mismatch


def test_edited_shadows_are_new_and_exported():
    r, idx, cfg = _run({"r1.fba": "NEW123456-FBA", "r1.fbm": "NEW123456-FBM"})
    assert r.fba == "NEW123456-FBA" and not r.fba_on_sc
    assert r.fbm == "NEW123456-FBM" and not r.fbm_on_sc
    assert r.fba_mismatch is None and r.fbm_mismatch is None
    files = cp.build_files([r], cfg, tag="T", index=idx)
    bulk = _sheet_values(files, "Bulk")
    skus = [row[0] for row in bulk[1:]]
    assert "NEW123456-FBA" in skus and "NEW123456-FBM" in skus
    assert "NEW123456" not in skus          # the main already exists -> not recreated
    amz = _sheet_values(files, "AMZ")
    assert ["NEW123456", "NEW123456-FBA", 164] in amz
    assert ["NEW123456", "NEW123456-FBM", 164] in amz


def test_edit_to_another_existing_sku_stays_existing():
    r, _idx, _cfg = _run({"r1.fba": "NEW123456"})   # an SKU that already exists
    assert r.fba_on_sc


def test_edited_kit_shadow_goes_to_kits_file():
    r, idx, cfg = _run({"r1.fba": "NEW123456_QY2-FBA", "r1.fbm": "NEW123456_QY2-FBM"}, pack=2)
    assert r.is_kit and not r.fba_on_sc and not r.fbm_on_sc
    assert r.kit_value == "NEW123456_QY2"
    files = cp.build_files([r], cfg, tag="T", index=idx)
    kits = _sheet_values(files, "Kits")
    assert ["NEW123456_QY2-FBA", "NEW123456", 2, "Independent"] in kits
    assert ["NEW123456_QY2-FBM", "NEW123456", 2, "All_Components"] in kits
