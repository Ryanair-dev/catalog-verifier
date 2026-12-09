from services.analytics.matching_core.adapter import SCORING_METHODS, score_pair


def test_old_scorer_is_a_scoring_method_and_scores_like_before():
    assert "old" in SCORING_METHODS
    source = {"title": "TIC TAC ORANGE SINGLES 1.7OZ", "brand": "Tic Tac", "upc": "009800001033",
              "itemid": "", "mpn": ""}
    same = {"asin": "B0CCCY1PVH", "title": "Tic Tac Orange Mints, 1.7 oz", "brand": "Tic Tac",
            "manufacturer": "Ferrero", "upc": "009800001033", "mpn": "", "attributes": {}}
    other = {"asin": "B000000000", "title": "Colgate Toothpaste 4.6 oz", "brand": "Colgate",
             "manufacturer": "Colgate-Palmolive", "upc": "035000764102", "mpn": "", "attributes": {}}
    s1, v1 = score_pair(source, same, method="old")
    s2, v2 = score_pair(source, other, method="old")
    assert s1["scoring_method"] == "old" and "Old scorer" in s1["explanation"]["summary"]
    assert v1 == "verified" and s1["confidence_score"] == 100     # UPC exact match = automatic 100
    assert v2 == "not_approved"
