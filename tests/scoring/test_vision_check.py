"""AI image check (the services/analytics/vision_check package, split 2026-12-04): which approved pairs it checks, the
caching, the pack wording in the question, "no image", and the photo-link reader the saved records use.
The AI itself is replaced by a fake in these tests.

    python -m pytest -q tests/scoring/test_vision_check.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

import harness

harness.use_scoring_db(Path(tempfile.mkdtemp()))

from services import database  # noqa: E402
from services.analytics import vision_check as vc  # noqa: E402


def test_listing_image_urls_main_first_and_capped():
    raw = {"images": [{"marketplaceId": "X", "images": [
        {"variant": "PT01", "link": "u2"},
        {"variant": "MAIN", "link": "u1"},
        {"variant": "PT02", "link": "u3"},
        {"variant": "PT03", "link": "u4"},
        {"variant": "PT01", "link": "u2"},          # duplicate
    ]}]}
    assert vc.listing_image_urls(raw) == ["u1", "u2", "u3"]
    assert vc.listing_image_urls({}) == []


@pytest.fixture()
def run_id():
    database.init_db()
    with database._LOCK, database._connect() as c:
        c.execute("DELETE FROM analytics_candidates"); c.execute("DELETE FROM analytics_catalog_rows")
        c.execute("DELETE FROM analytics_runs"); c.execute("DELETE FROM vision_cache")
        c.execute("DELETE FROM vision_fp_cache")
        c.execute("INSERT INTO analytics_runs(id,name,scoring_method) VALUES (5,'t','cascade')")
        c.execute("INSERT INTO analytics_catalog_rows(run_id,row_idx,data_json,extracted_json) VALUES (5,0,?,?)",
                  (json.dumps({"title": "BIOFREEZE Cream Jar 24 (8x3)/3 oz.", "brand": "Biofreeze"}),
                   json.dumps({"keyword_specs": "Biofreeze Cream 3 oz"})))

        def cand(asin, verdict, scores, images):
            c.execute("INSERT INTO analytics_candidates(run_id,row_idx,asin,confidence,verdict,data_json) "
                      "VALUES (5,0,?,90,?,?)",
                      (asin, verdict, json.dumps({"amazon": {"asin": asin, "title": "t", "images": images},
                                                  "scores": scores})))
        cand("B0PLAIN001", "verified", {"signals": {"upc": 0}, "pack": {"multiplier": 2}}, ["u1", "u2"])
        cand("B0BARCODE1", "verified", {"signals": {"upc": 1}, "reasons": ["rule:1_brand+upc"]}, ["u1"])
        cand("B0NOIMG001", "verified", {"signals": {}}, [])
        cand("B0REVIEW01", "review", {"signals": {}}, ["u1"])
    return 5


def test_approved_pairs_are_checked_review_is_not(run_id):
    items = {i["asin"]: i for i in vc.eligible_items(run_id)}
    # barcode approvals are IN since 04.12 (pack-only question); only the Review item stays out
    assert set(items) == {"B0PLAIN001", "B0NOIMG001", "B0BARCODE1"}
    assert vc.count_eligible(run_id) == 3
    assert items["B0BARCODE1"]["barcode_confirmed"] is True
    assert "Judge ONLY the pack" in vc._user_text(items["B0BARCODE1"])
    assert items["B0PLAIN001"]["barcode_confirmed"] is False
    assert "Judge ONLY the pack" not in vc._user_text(items["B0PLAIN001"])


def test_pack_note_is_in_the_question(run_id):
    item = next(i for i in vc.eligible_items(run_id) if i["asin"] == "B0PLAIN001")
    assert "2-pack" in vc._user_text(item)
    assert "BIOFREEZE Cream Jar" in vc._user_text(item)


def test_no_image_answer_and_cache(run_id, monkeypatch):
    calls = {"n": 0}

    def fake_claude(client, item):
        calls["n"] += 1
        return "different", "photo shows a roll-on, the vendor item is a cream"
    monkeypatch.setattr(vc.ai_calls, "_call_claude", fake_claude)

    by_asin = {i["asin"]: i for i in vc.eligible_items(run_id)}
    assert vc._check_one(object(), True, by_asin["B0NOIMG001"])[0] == "no_image"
    assert calls["n"] == 0                                          # no photos -> no paid call
    v1 = vc._check_one(object(), True, by_asin["B0PLAIN001"])
    v2 = vc._check_one(object(), True, by_asin["B0PLAIN001"])      # second time: from the cache
    assert v1[0] == "different" and v2 == v1
    assert calls["n"] == 1


def test_pipeline_writes_answers_and_status(run_id, monkeypatch):
    monkeypatch.setattr(vc.ai_calls, "_make_client", lambda: (object(), True))
    monkeypatch.setattr(vc.ai_calls, "_call_claude", lambda client, item: ("same", "same cream"))
    vc._pipeline(run_id)
    with database._connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute(
            "SELECT asin, image_verdict, image_reason FROM analytics_candidates WHERE run_id=?", (run_id,))}
        st = c.execute("SELECT image_check_status, image_check_done, image_check_total "
                       "FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    assert rows["B0PLAIN001"][0] == "same"
    assert rows["B0NOIMG001"][0] == "no_image"
    assert rows["B0BARCODE1"][0] == "same"             # since 04.12: checked too (pack-only question)
    assert rows["B0REVIEW01"][0] is None               # Review stays untouched
    assert st[0].startswith("Done") and st[1] == st[2] == 3


def test_estimate_shape():
    est = vc.estimate_cost(40)
    assert est["candidate_count"] == 40 and 0 < est["cost_usd_est"] < 1
