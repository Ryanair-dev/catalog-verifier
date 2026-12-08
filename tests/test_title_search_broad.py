from services.analytics import runner
from services.analytics.parser import SourceRow


class FakeAPI:
    def __init__(self):
        self.terms = []

    def search_by_keywords(self, term, page_token=None, page_size=20):
        self.terms.append(term)
        items = [{"asin": "B002J9HBXE"}] if "roll-on 3 oz" in term else [{"asin": "B0HQR6SZSN"}, {"asin": "B002J9HBXE"}]
        return {"items": items}


def test_broad_query_added_and_listings_deduped(monkeypatch):
    monkeypatch.setattr(runner, "normalize_amazon_item", lambda it: dict(it))
    rows = [SourceRow(row_idx=0, title="BIOFREEZE Professional Roll-On Colorless 24(8x3)/3 oz.", brand="Biofreeze")]
    ext = {0: {"brand": "Biofreeze", "product_type": "roll-on",
               "search_keyword": "Biofreeze Professional Roll-On Colorless",
               "keyword_specs": "Biofreeze Professional Roll-On Colorless 3 oz"}}
    api = FakeAPI()
    out = runner._tier3_title(api, rows, max_pages=1, extracted_brands=ext)
    assert api.terms == ["Biofreeze Professional Roll-On Colorless", "Biofreeze roll-on 3 oz"]
    assert [it["asin"] for it in out[0]] == ["B0HQR6SZSN", "B002J9HBXE"]      # found twice, kept once


def test_broad_only_listing_is_never_auto_approved():
    s = {}
    assert runner._cap_broad_only("verified", s, [runner.BROAD_TITLE_SOURCE]) == "review" and s["broad_search_only"]
    assert runner._cap_broad_only("verified", {}, ["Title", runner.BROAD_TITLE_SOURCE]) == "verified"
    assert runner._cap_broad_only("verified", {}, ["UPC"]) == "verified"
    assert runner._cap_broad_only("not_approved", {}, [runner.BROAD_TITLE_SOURCE]) == "not_approved"


def test_broad_results_are_tagged_and_main_query_wins(monkeypatch):
    monkeypatch.setattr(runner, "normalize_amazon_item", lambda it: dict(it))
    rows = [SourceRow(row_idx=0, title="BIOFREEZE Professional Roll-On Colorless 24(8x3)/3 oz.", brand="Biofreeze")]
    ext = {0: {"brand": "Biofreeze", "product_type": "roll-on",
               "search_keyword": "Biofreeze Professional Roll-On Colorless",
               "keyword_specs": "Biofreeze Professional Roll-On Colorless 3 oz"}}
    out = runner._tier3_title(FakeAPI(), rows, max_pages=1, extracted_brands=ext)
    assert [(it["asin"], bool(it.get("_broad_only"))) for it in out[0]] == [("B0HQR6SZSN", False), ("B002J9HBXE", False)]
