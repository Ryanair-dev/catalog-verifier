"""Adapt Catalog Verifier's normalized records to the matcher scoring core.
"""
from __future__ import annotations

from functools import lru_cache

import logging
import threading
from typing import Any

from services.analytics.matching_core.models import Candidate, MatchResult, Offer, Verdict
from services.analytics.matching_core.matching.cascade import score as score_cascade
from services.analytics.matching_core.matching.attribute_compare import compare_attributes
from services.analytics.matching_core.matching.classifier import (
    explain as explain_classifier,
    score as score_classifier,
)
from services.analytics.data_cleaning.normalize import (
    candidate_part_number,
    brands_match,
    candidate_brand_matches,
    mpns_match,
    normalize_upc,
    upc_matches,
)
from services.analytics.matching_core.matching.scorer import score as score_weighted
from services.analytics.matching_core.matching.flags import unified_attrs_enabled
from services.analytics.matching_core.matching.variant_gate import (
    apply_gate,
    describe_gate,
    gate_for_pair,
    part_number_pins_variant,
)

import os as _ur_os
import re as _ur_re

from services.analytics.matching_core.matching.attr_extract import _tokens as _ur_tokens
from services.analytics.matching_core.matching.attr_extract import extract_amazon as _ur_extract_amazon
from services.analytics.matching_core.matching.attr_extract import extract_vendor as _ur_extract_vendor
from services.analytics.matching_core.matching.lexicon import gender_tokens as _ur_gender_tokens
from services.analytics.matching_core.matching.lexicon import get_lexicon as _ur_get_lexicon
from services.analytics.matching_core.matching.lexicon import variant_boxes_for as _ur_variant_boxes_for
from services.analytics.data_cleaning.normalize import brands_match as _ur_brands_match
from services.analytics.matching_core.matching.variation import compare_boxes as _ur_compare_boxes

_log = logging.getLogger(__name__)
_logged_scorers: set[str] = set()
_log_lock = threading.Lock()

SCORING_METHODS = frozenset({"weighted", "cascade", "classifier", "old"})
# "old" is the scorer from before matching_core (services/analytics/old_matcher.py), run PURE:
# no variant gate, no pack rules, no decisive brand+MPN, no UPC-unconfirmed check.
OLD_MATCHER_BUILD = "old matcher.py (pre-matching_core, before Nov 2026)"
_SCORERS = {
    "weighted": score_weighted,
    "cascade": score_cascade,
    "classifier": score_classifier,
}

_OFFER_FIELDS = {
    "upc": ("UPC/EAN", "upc", "UPC", "EAN", "GTIN"),
    "mpn": ("Item ID", "itemid", "mpn", "MPN", "Part Number", "part_number"),
    "title": ("Vendor Title", "title", "Title", "Item Name", "item_name"),
    "brand": ("Brand", "brand"),
}
_CANDIDATE_FIELDS = {
    "title": ("Title", "title", "Item Name", "item_name", "Product Title"),
    "brand": ("Brand", "brand", "Manufacturer", "manufacturer"),
    "mpn": (
        "Product Codes: PartNumber", "Part Number", "part_number",
        "Model", "model_number", "MPN", "mpn",
    ),
    "upc": (
        "Product Codes: UPC", "Product Codes: EAN", "Product Codes: GTIN",
        "upc", "UPC", "ean", "EAN", "gtin", "GTIN", "identifier_value",
    ),
}
_ATTRIBUTE_FIELDS = {
    "color": ("Color", "color"),
    "size": ("Size", "size"),
    "material": ("Material", "material"),
    "scent": ("Scent", "scent", "Fragrance", "fragrance"),
    "flavor": ("Flavor", "flavor"),
}


def _first_value(record: dict[str, Any], fields: tuple[str, ...]) -> str:
    for field in fields:
        value = record.get(field)
        if isinstance(value, (list, tuple)):
            value = next((part for part in value if part not in (None, "")), "")
        if isinstance(value, dict):
            value = value.get("value") or ""
        text = str(value or "").strip()
        if text:
            return text.replace(";", "|").replace(",", "|").split("|", 1)[0].strip()
    return ""


def _mapped_attributes(
    record: dict[str, Any], aliases: dict[str, tuple[str, ...]],
) -> dict[str, str]:
    found: dict[str, str] = {}
    existing = record.get("attributes") or record.get("_attributes")
    if isinstance(existing, dict):
        for key, value in existing.items():
            if value not in (None, ""):
                found[str(key).strip().lower()] = str(value).strip()
    for canonical, fields in aliases.items():
        value = _first_value(record, fields)
        if value:
            found[canonical] = value
    return found


def build_export_pair(
    source: dict[str, Any],
    amazon: dict[str, Any],
    *,
    sources: list[str] | None = None,
) -> tuple[Offer, Candidate]:
    """Map Verification/Keepa export rows into the matcher's input models."""
    offer = Offer(
        offer_id=str(source.get("row_idx", "")),
        title=_first_value(source, _OFFER_FIELDS["title"]) or None,
        raw_text=_first_value(source, _OFFER_FIELDS["title"]) or None,
        brand=_first_value(source, _OFFER_FIELDS["brand"]) or None,
        upc=_first_value(source, _OFFER_FIELDS["upc"]) or None,
        mpn=_first_value(source, _OFFER_FIELDS["mpn"]) or None,
        attributes=_mapped_attributes(source, {}),
    )
    candidate = Candidate(
        asin=(
            _first_value(amazon, ("ASIN", "asin", "Asin"))
            or _first_value(source, ("ASIN", "asin", "Asin"))
        ),
        title=_first_value(amazon, _CANDIDATE_FIELDS["title"]) or None,
        brand=_first_value(amazon, _CANDIDATE_FIELDS["brand"]) or None,
        manufacturer=_first_value(amazon, ("Manufacturer", "manufacturer")) or None,
        upc=_first_value(amazon, _CANDIDATE_FIELDS["upc"]) or None,
        mpn=_first_value(amazon, _CANDIDATE_FIELDS["mpn"]) or candidate_part_number(amazon) or None,
        attributes={
            key: [value]
            for key, value in _mapped_attributes(amazon, _ATTRIBUTE_FIELDS).items()
        },
        bullet_points=[
            str(value).strip()
            for value in (amazon.get("bullet_point") or amazon.get("bullet_points") or [])
            if value not in (None, "")
        ] if isinstance(amazon.get("bullet_point") or amazon.get("bullet_points") or [], (list, tuple)) else [],
        description=_first_value(amazon, ("Description", "description", "product_description")) or None,
        found_via=",".join(sources or []),
    )
    return offer, candidate


def score_export_pair(
    source: dict[str, Any],
    amazon: dict[str, Any],
    *,
    method: str = "weighted",
    mode: str = "cpg",
    sources: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Score old-format catalog/Amazon rows with the selected matcher scorer."""
    if method not in SCORING_METHODS:
        raise ValueError(f"Unsupported scoring method: {method}")
    if not (
        _first_value(amazon, ("ASIN", "asin", "Asin"))
        or _first_value(source, ("ASIN", "asin", "Asin"))
    ):
        return {
            "confidence_score": 0.0,
            "scoring_method": method,
            "signals": {},
            "reasons": ["No candidate ASIN"],
            "upc_match": False,
            "brand_confirmed": False,
            "effective_pack": None,
        }, "not_approved"
    offer, candidate = build_export_pair(source, amazon, sources=sources)
    if method == "old":
        return _score_old(
            {"title": offer.raw_text or offer.title or "", "brand": offer.brand or "",
             "upc": offer.upc or "", "itemid": offer.mpn or "", "mpn": offer.mpn or ""},
            {"asin": candidate.asin, "title": candidate.title or "", "brand": candidate.brand or "",
             "manufacturer": candidate.manufacturer or "", "upc": candidate.upc or "",
             "mpn": candidate.mpn or "", "attributes": candidate.attributes or {}},
            mode=mode,
        )
    result = score_models(offer, candidate, method=method, mode=mode)
    scores = result_to_scores(result, method, offer, candidate)
    first = {k: (v[0] if isinstance(v, (list, tuple)) and v else v) for k, v in (candidate.attributes or {}).items()}
    info = _pack_info({"title": offer.raw_text or offer.title or "", "upc": offer.upc, "itemid": offer.mpn},
                      {**first, "asin": candidate.asin, "title": candidate.title or ""})
    scores["pack"] = info
    scores["effective_pack"] = info.get("multiplier")
    return scores, ("not_approved" if result.verdict is Verdict.REJECTED else result.verdict.value)


def _line_fit_upgrade(result: MatchResult, source: dict[str, Any], offer: Offer, candidate: Candidate,
                      gate: dict[str, Any] | None = None) -> MatchResult:
    """Cascade reached only its weak title fallback because Amazon's title is long ("Pain Relief Cream, Menthol
    Cream for Arthritis, Knee, Neck ... 3 oz (2 Pack)" vs "Cream Jar 3 oz."): when the brand agrees, no attribute
    differs and the listing names exactly this row's product line among all lines of the vendor file
    (product_line.LineIndex.only_best_fit), trust the title like rule 5 (90).  The shared variant gate still
    runs after this, so any size / color / count difference still sends it to Review or rejects it."""
    from services.analytics.matching_core.matching.product_line import index_for
    s = result.signals or {}
    if (not any(str(r).startswith("rule:fallback") for r in result.reasons) or not s.get("brand")
            or s.get("attrs_mismatched") or "mpn_field_conflict" in result.reasons):
        return result
    index = index_for(source.get("run_id"))
    boxes = (gate or {}).get("boxes") or {}
    if any(v == "mismatch" for v in boxes.values()):
        return result                 # any attribute in conflict (even one the gate only notes): no title trust
    # only a match that can TELL SIBLINGS APART unlocks them: the printed count or the color. A shared value
    # (both gel tubes are 4 oz) proves nothing, and unlocked wrong colors on it (eval, 2026-11-30).
    confirmed = any(boxes.get(b) == "match" for b in ("units", "color"))
    if not index or not index.only_best_fit(offer.raw_text or offer.title, offer.brand, candidate.title, confirmed):
        return result
    reasons = ["rule:5b_line_fit" if str(r).startswith("rule:fallback") else r for r in result.reasons]
    return result.model_copy(update={"confidence": 90.0, "verdict": Verdict.VERIFIED, "reasons": reasons})


def _title_trust_check(result: MatchResult, source: dict[str, Any], offer: Offer, candidate: Candidate) -> MatchResult:
    """Rule 5 (title similarity alone made 90): when the vendor file says the listing could be ANOTHER row's
    product, or the listing is a bundle, a person decides (Review 89).  BIOFREEZE 2026-11-30: a "Cream +
    Overnight Cream" bundle and a Roll-On listing on the Gel Tube row were approved on the title alone."""
    if result.verdict is not Verdict.VERIFIED or not any(str(r) == "rule:5_fuzzy72" for r in result.reasons):
        return result
    from services.analytics.matching_core.matching.product_line import index_for
    index = index_for(source.get("run_id"))
    conflict = index.title_trust_conflict(offer.raw_text or offer.title, offer.brand, candidate.title) if index else None
    if not conflict:
        return result
    return result.model_copy(update={
        "confidence": 89.0, "verdict": Verdict.REVIEW,
        "reasons": list(result.reasons) + [f"title_trust_{conflict}"]})


def _pack_info(source: dict[str, Any], amazon: dict[str, Any],
               extracted: dict[str, Any] | None = None) -> dict[str, Any]:
    """Vendor units per Amazon sale (services/analytics/pack_multiplier.py), computed once per pair: goes into
    scores["pack"] (number, sure / probably / not sure, why) and scores["effective_pack"] (the number; read by
    the runner, Verify, Scans and the Keepa matcher), and tells the barcode cap when the listing is a multipack.
    Never breaks scoring."""
    try:
        from services.analytics import pack_multiplier
        return pack_multiplier.compute(source, amazon, extracted)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("[adapter] pack failed for %s: %s", amazon.get("asin"), exc)
        return {"multiplier": None, "status": "not_sure", "why": "Could not work out the pack."}


def _score_old(
    source: dict[str, Any],
    amazon: dict[str, Any],
    extracted: dict[str, Any] | None = None,
    mode: str = "cpg",
) -> tuple[dict[str, Any], str]:
    """Score with the OLD scorer, exactly as it was: old_matcher.py alone decides.

    None of the new rules run here on purpose — the option exists so results can be
    compared against the current scorers."""
    from services.analytics import old_matcher
    scores = old_matcher.score_amazon_item(source, amazon, extracted=extracted, mode=mode)
    verdict = scores.pop("verdict")
    conf = float(scores.get("confidence_score") or 0.0)
    hits = [k for k, v in scores.items() if k.endswith("_mismatch") and v]
    factors = [
        f"Brand: {scores.get('brand_score', 0)} of 70",
        f"Product type: {scores.get('product_type_similarity', 0)} of 20",
        f"Part number: {scores.get('mpn_score', 0)} of 10",
    ]
    # medical: barcodes are not an identifier there, so an unmatched UPC is not worth a line;
    # a MATCHED one still shows, because it is what made the score 100
    if scores.get("upc_match"):
        factors.append("UPC exact match: yes (automatic 100)")
    elif mode != "medical":
        factors.append("UPC exact match: no")
    if hits:
        factors.append("Contradictions: " + ", ".join(h.removesuffix("_mismatch").replace("_", " ") for h in hits))
    summary = (f"Old scorer: {conf:.0f} of 100 (90+ Approved, 35+ Review). "
               "Scored by the matcher from before the rewrite; none of the new rules "
               "(packs, variant check, decisive brand+MPN, UPC double-check) were applied. "
               f"Matcher build {OLD_MATCHER_BUILD}.")
    scores.update({
        "scoring_method": "old",
        "signals": {},
        "reasons": hits,
        "explanation": {"summary": summary, "factors": factors},
        "matcher_build": OLD_MATCHER_BUILD,
    })
    return scores, verdict


def score_pair(
    source: dict[str, Any],
    normalized: dict[str, Any],
    *,
    method: str = "weighted",
    mode: str = "cpg",
    extracted: dict[str, Any] | None = None,
    sources: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Score a retrieved Amazon item without changing Catalog Verifier retrieval."""
    if method == "old":
        return _score_old(source, normalized, extracted=extracted, mode=mode)
    offer, candidate = build_pair(
        source, normalized, extracted=extracted, sources=sources,
    )
    mpn_same = bool(offer.mpn and candidate.mpn and mpns_match(offer.mpn, candidate.mpn))
    mpn_brand_match = bool(
        mpn_same and candidate_brand_matches(offer.brand, candidate.brand, candidate.manufacturer)
    )
    # A sub-brand learned from Amazon (services/analytics/brand_families.py: Hygea -> PDI) counts as the
    # brand here, and ONLY here: same exact MPN + learned sub-brand = same item.
    family = None
    if mpn_same and not mpn_brand_match:
        try:
            from services.analytics.brand_families import family_pair
            family = family_pair(offer.brand, candidate.brand, candidate.manufacturer)
        except Exception:  # noqa: BLE001 - no learned pairs available: the rule works as before
            family = None
        mpn_brand_match = bool(family)
    pack_info = _pack_info(source, normalized, extracted)
    # the pack module is SURE (the listing's title and fields both say N, or a person confirmed it):
    # the count difference is EXPLAINED, so the variant gate must not call it a conflict (2026-12-07)
    pack_explained = bool((pack_info.get("multiplier") or 1) > 1
                          and pack_info.get("status") in ("confirmed", "sure", "probably"))
    if mpn_brand_match:
        result = MatchResult(
            offer_id=offer.offer_id,
            asin=candidate.asin,
            confidence=100.0,
            verdict=Verdict.VERIFIED,
            signals={"mpn": 100.0, "brand": 100.0},
            reasons=["mpn_brand_match"],
        )
        gate = None
    else:
        if pack_explained:
            # the pack is understood and carried in the multiplier, so the pack wording in the
            # listing title ("Pack of 4") only drags title similarity down: compare without it
            from services.analytics.data_cleaning.normalize import strip_pack_phrase
            stripped = strip_pack_phrase(candidate.matching_title or candidate.title)
            if stripped:
                candidate = candidate.model_copy(update={"matching_title": stripped})
        result = score_models(offer, candidate, method=method, mode=mode)
        # Shared variant check on the unified attribute boxes: same for weighted, cascade, classifier.
        barcode_ok = bool(
            offer.upc and candidate.upc
            and upc_matches(normalize_upc(offer.upc), normalize_upc(candidate.upc))
        )
        gate = (gate_for_pair(source, normalized, extracted, barcode_confirmed=barcode_ok,
                              pack_explained=pack_explained)
                if unified_attrs_enabled() else None)
        if method == "cascade":
            result = _line_fit_upgrade(result, source, offer, candidate, gate)
            result = _title_trust_check(result, source, offer, candidate)
        if gate:
            result = apply_gate(result, gate)
        # SAME BRAND, NO IDs TO VERIFY BY: a pack listing carries its own barcode, never the single
        # unit's, so a pack of the right product often matches NO identifier at all and dies at the
        # fallback score.  When the brand agrees, the variant gate sees no conflict (flavor, size,
        # color all clear) and the titles are at least half-similar, a person should look at it
        # instead - Review, never auto-approve (Cencora Tiger Balm 3-packs, 2026-12-09).
        if (method == "cascade"
                and result.verdict is Verdict.REJECTED
                and "rule:fallback_fuzzy" in result.reasons        # every real rule failed, clean (no hard mismatch)
                and not barcode_ok
                and candidate_brand_matches(offer.brand, candidate.brand, candidate.manufacturer)
                and (gate is None or not gate["hard"])
                and float(result.signals.get("fuzzy") or 0) >= 50.0):
            result = result.model_copy(update={
                "verdict": Verdict.REVIEW,
                "confidence": max(float(result.confidence), 40.0),
                "reasons": list(result.reasons) + ["same_brand_no_ids_review"],
            })
    # UPC differs, but brand + exact part number + title match: a likely match that needs a check.  With the
    # run's LLM verifier on it stays approved (the verifier audits every approval; flagged -> Review); without
    # it, nobody checks it, so it goes to Review.
    upc_unconfirmed = "upc_unconfirmed" in result.reasons
    # MEDICAL supplies: the reorder/part number is the identifier everyone uses; vendor files carry
    # case/box barcodes, so a differing UPC is normal there — not mentioned, not sent to Review
    # (Hollister 97641-100, 2026-12-03).  CPG keeps the check: there a differing barcode often
    # really is another variant.
    if mode == "medical" and upc_unconfirmed:
        upc_unconfirmed = False
        result = result.model_copy(update={
            "reasons": [r for r in result.reasons if r != "upc_unconfirmed"],
        })
    # a MULTIPACK listing carries its own barcode, never the single unit's, so there a differing barcode is
    # expected and is no reason for a person to check (2026-11-30, BIOFREEZE: 2- and 3-packs held at 89)
    multipack = (pack_info.get("multiplier") or 1) > 1 and pack_info.get("status") in ("confirmed", "sure", "probably")
    needs_check = (upc_unconfirmed and result.verdict is Verdict.VERIFIED and not multipack
                   and not _run_has_verifier(source.get("run_id")))
    if needs_check:
        result = result.model_copy(update={
            "verdict": Verdict.REVIEW, "confidence": min(float(result.confidence), 89.0),
            "reasons": list(result.reasons) + ["upc_unconfirmed_needs_check"],
        })
    scores = result_to_scores(result, method, offer, candidate)
    scores["pack"] = pack_info
    scores["effective_pack"] = pack_info.get("multiplier")
    scores["mpn_brand_match"] = mpn_brand_match
    if family:
        scores["brand_family"] = f"{family[0]} → {family[1]}"      # shown in the reason; listed on the run page
        explanation = scores.get("explanation")
        if isinstance(explanation, dict):
            explanation["summary"] = (f"Brand (learned sub-brand {family[0]} → {family[1]}) and MPN match; "
                                      "verified at 100. Other matching rules were not applied.")
    scores["upc_unconfirmed"] = upc_unconfirmed
    if "mpn_field_conflict" in result.reasons:
        scores["mpn_field_conflict"] = True        # shown as "Item ID / MPN mismatch"
    scores["matcher_build"] = MATCHER_BUILD
    if isinstance(scores.get("explanation"), dict):
        scores["explanation"]["summary"] = f"{scores['explanation'].get('summary') or ''} Matcher build {MATCHER_BUILD}.".strip()
    scores["upc_unconfirmed_needs_check"] = needs_check
    if "same_brand_no_ids_review" in result.reasons and isinstance(scores.get("explanation"), dict):
        explanation = scores["explanation"]
        explanation["summary"] = (
            f"{explanation.get('summary') or ''} Same brand and nothing conflicts, but this listing "
            "shows no barcode or part number to verify by (normal for packs) - sent to Review for a "
            "human look."
        ).strip()
    if upc_unconfirmed and result.verdict is not Verdict.REJECTED and isinstance(scores.get("explanation"), dict):
        note = ("UPC differs, but brand, part number and title match (one product can have several barcodes). "
                + ("Sent to Review for a check; tick 'LLM approval verifier' to have AI check these "
                   "automatically." if needs_check else "The LLM approval verifier double-checks it."))
        explanation = scores["explanation"]
        explanation["summary"] = f"{explanation.get('summary') or ''} {note}".strip()
    if gate:
        scores["variant_check"] = {
            "hard": gate["hard"], "soft": gate["soft"], "boxes": gate["boxes"],
            "open": gate.get("open", []),
            "lexicon": gate.get("lexicon"),          # version of the word lists that produced this verdict
            "categories": gate.get("categories"),    # product categories used by the variant rules
        }
        note = describe_gate(gate)
        explanation = scores.get("explanation")
        if note and isinstance(explanation, dict):
            explanation["summary"] = f"{explanation.get('summary') or ''} {note}".strip()
    verdict = result.verdict.value
    return scores, "not_approved" if verdict == "rejected" else verdict


# Shown at the end of every score's explanation ("Matcher build ..."), so an export always tells which code
# scored it.  Bump it with every scoring change.
MATCHER_BUILD = "2026-12-09 (same brand + no IDs to verify by -> Review, not rejected)"


@lru_cache(maxsize=512)
def _run_has_verifier(run_id: Any) -> bool:
    """The run was started with "LLM approval verifier" ticked.  False without a run (Quick Search) or on error."""
    if not run_id:
        return False
    try:
        from services import database
        with database._connect() as conn:
            row = conn.execute("SELECT use_llm_verifier FROM analytics_runs WHERE id=?", (int(run_id),)).fetchone()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001
        return False


def build_pair(
    source: dict[str, Any],
    normalized: dict[str, Any],
    *,
    extracted: dict[str, Any] | None = None,
    sources: list[str] | None = None,
) -> tuple[Offer, Candidate]:
    extracted = extracted or {}
    offer = Offer(
        offer_id=str(source.get("row_idx", "")),
        title=str(extracted.get("keyword_specs") or source.get("title") or ""),
        raw_text=str(source.get("title") or ""),
        brand=str(source.get("brand") or extracted.get("brand") or "") or None,
        upc=str(source.get("upc") or "") or None,
        mpn=str(source.get("mpn") or source.get("itemid") or "") or None,
    )
    candidate_attrs = dict(normalized.get("attributes") or {})
    for pack_key in ("item_package_quantity", "number_of_items"):
        pack_value = normalized.get(pack_key)
        if pack_value not in (None, "", 0, "0"):
            candidate_attrs[pack_key] = pack_value
    candidate = Candidate(
        asin=str(normalized.get("asin") or ""),
        title=str(normalized.get("title") or ""),
        matching_title=str(normalized.get("matching_title") or "") or None,
        brand=str(normalized.get("brand") or normalized.get("manufacturer") or "") or None,
        manufacturer=str(normalized.get("manufacturer") or "") or None,
        upc=str(normalized.get("upc") or normalized.get("ean") or normalized.get("gtin") or "") or None,
        mpn=candidate_part_number(normalized) or None,
        attributes={
            str(key): [str(value)]
            for key, value in candidate_attrs.items()
            if value is not None and str(value).strip()
        },
        bullet_points=[
            str(point) for point in (normalized.get("bullet_points") or [])
            if point is not None and str(point).strip()
        ],
        description=str(normalized.get("description") or "") or None,
        found_via=",".join(sources or []),
    )
    return offer, candidate



def score_models(offer: Offer, candidate: Candidate, *, method: str, mode: str = "cpg") -> MatchResult:
    if method not in SCORING_METHODS:
        raise ValueError(f"Unsupported scoring method: {method}")
    with _log_lock:
        if method not in _logged_scorers:
            _logged_scorers.add(method)
            _log.info(
                "[matching-core] scorer invoked: method=%s mode=%s",
                method,
                mode,
            )
    scorer = _SCORERS[method]
    return scorer(offer, candidate, mode=mode) if method == "cascade" else scorer(offer, candidate)


def result_to_scores(
    result: MatchResult, method: str, offer: Offer, candidate: Candidate,
) -> dict[str, Any]:
    signals = dict(result.signals)
    reasons = list(result.reasons)
    confidence = float(result.confidence)
    manufacturer_match = brands_match(offer.brand, candidate.manufacturer)
    brand_match = candidate_brand_matches(
        offer.brand, candidate.brand, candidate.manufacturer,
    )
    manufacturer_factor = (
        [f"Amazon manufacturer matches input brand: {'yes' if manufacturer_match else 'no'}"]
        if candidate.manufacturer else []
    )
    mismatches = [
        reason.removesuffix("_mismatch").replace("_", " ")
        for reason in reasons
        if reason.endswith("_mismatch")
    ]
    explanation: dict[str, Any]
    if "mpn_brand_match" in reasons:
        explanation = {
            "summary": "Brand and MPN match; verified at 100. Other matching rules were not applied.",
            "factors": ["Brand matches", "MPN matches"],
        }
    elif method == "weighted":
        names = (("upc", "UPC"), ("mpn", "part number"), ("brand", "brand"), ("title", "title"))
        used = [(label, signals[key]) for key, label in names if key in signals]
        set_aside = "upc_unconfirmed" in reasons           # UPC differs, left out (brand + part no + title)
        # a UPC both sides HAVE is never "missing": it was set aside (differs) — in medical mode
        # silently, because there a differing barcode is normal (case vs unit codes, 2026-12-03)
        missing = [label for key, label in names
                   if key not in signals and not (key == "upc" and (set_aside or (offer.upc and candidate.upc)))]
        total = sum(value for _, value in used)
        summary = (
            "Weighted: " + " + ".join(f"{label} {value:.1f}" for label, value in used)
            + f" = {total:.1f} (points out of 100)."
        )
        if missing:
            summary += (
                f" Not compared (missing on one side): {', '.join(missing)}; "
                "their weight was shared by the others."
            )
        if set_aside:
            summary += " UPC set aside (it differs)."
        if mismatches:
            summary += f" Hard mismatch cap applied ({', '.join(mismatches)}); final score {confidence:.1f}."
        elif signals.get("upc", 0) > 0 and confidence > total + 0.05:
            summary += (
                f" UPC match: score raised to {confidence:.1f} "
                "(a UPC match is worth at least 90, or 100 with the same brand)."
            )
        elif "upc" not in signals and "mpn" not in signals and confidence < total - 0.05:
            summary += (
                f" No UPC or part number to compare, so the score is limited to {confidence:.1f} "
                "(never approved on brand and title alone)."
            )
        explanation = {
            "summary": summary,
            "factors": [f"{label}: {value:.1f} points" for label, value in used]
                       + manufacturer_factor
                       + ([f"Hard mismatch: {', '.join(mismatches)}"] if mismatches else []),
        }
    elif method == "cascade":
        rule = next(
            (reason.removeprefix("rule:") for reason in reasons if reason.startswith("rule:")),
            "fallback_fuzzy",
        )
        blocked_by_mismatch = rule.endswith("+blocked_by_mismatch")
        if blocked_by_mismatch:
            rule = rule.removesuffix("+blocked_by_mismatch")
        rule_labels = {
            "1_brand+upc": "Rule 1: brand + UPC",
            "1_brand+mpn": "Rule 1: brand + MPN",
            "2_upc+1attr": "Rule 2: UPC + at least one matching attribute",
            "2_mpn+1attr": "Rule 2: MPN + at least one matching attribute",
            "2b_upc_alone": "Rule 2b: UPC alone (nothing contradicts it)",
            "3_brand+all_attrs": "Rule 3: brand + all comparable attributes",
            "4_all_attrs+fuzzy70": "Rule 4: all comparable attributes + title similarity",
            "5_fuzzy72": "Rule 5: title similarity",
            "6_all_attrs": "Rule 6: all comparable attributes",
            "7_mpn_in_amz_text": "Rule 7: MPN found in Amazon text",
            "7_mpn_in_amz_text+1attr": "Rule 7: MPN in Amazon text + matching attribute",
            "fallback_fuzzy": "Fallback: half of fuzzy title similarity (capped at 60)",
        }
        attributes = compare_attributes(offer, candidate)
        attr_labels = {"volume": "Volume", "color": "Color", "size": "Apparel size", "count": "Bundle count"}
        own_check = " (scorer's own title check)"
        attr_factors = [
            f"{attr_labels[name]}{own_check}: {value.value}"
            for name, value in attributes.items()
        ]
        summary = f"{rule_labels.get(rule, rule)} produced {confidence:.1f}."
        if blocked_by_mismatch:
            summary += f" A hard attribute mismatch capped the score at {confidence:.1f}."
        explanation = {
            "summary": summary,
            "factors": [
                f"Brand agreement: {'yes' if signals.get('brand') else 'no'}",
                *manufacturer_factor,
                f"UPC match: {'yes' if signals.get('upc') else 'no'}",
                f"MPN match: {'yes' if signals.get('mpn') else 'no'}",
                f"Title similarity: {signals.get('fuzzy', 0):.1f}%",
                *attr_factors,
            ],
        }
    else:
        classifier_explanation = explain_classifier(offer, candidate)
        probability = float(signals.get("match_probability", confidence / 100))
        summary = (
            f"Classifier predicted {probability * 100:.1f}% match probability "
            f"({result.verdict.value}). This is a model probability, not a weighted point sum."
        )
        explanation = {
            "summary": summary,
            "factors": classifier_explanation["input_factors"],
            "global_importance": classifier_explanation["global_importance"],
        }

    scores: dict[str, Any] = {
        "confidence_score": confidence,
        "scoring_method": method,
        "scoring_verdict": "not_approved" if result.verdict is Verdict.REJECTED else result.verdict.value,
        "signals": signals,
        "reasons": reasons,
        "explanation": explanation,
        "upc_match": bool(
            offer.upc and candidate.upc
            and upc_matches(normalize_upc(offer.upc), normalize_upc(candidate.upc))
        ),
        "brand_confirmed": brand_match,
        "manufacturer_confirmed": manufacturer_match,
    }
    for key in (
        "size_mismatch", "apparel_size_mismatch", "linear_size_mismatch",
        "count_mismatch", "color_mismatch", "brand_mismatch",
    ):
        scores[key] = any(reason == key for reason in reasons)
    scores["size_mismatch"] = scores["size_mismatch"] or any(
        reason == "volume_mismatch" for reason in reasons
    )
    return scores

_UR_STATED = ("color", "size", "finish", "type", "flavor", "scent", "gender", "count")
_UR_BY_CATEGORY = {"color", "size", "flavor", "scent"}
_UR_CONTRADICT = ("color", "size", "finish", "type", "flavor", "scent", "gender", "shade_code", "material",
                  "volume_ml", "weight_g", "units", "model")
_UR_NOTE = ("color", "finish", "size", "type", "flavor", "scent", "gender", "count", "model", "style")
_UR_SOURCE = {"vendor_column": "vendor file", "ai": "AI", "title": "title", "amazon_field": "Amazon field",
              "ai_title": "AI-expanded title"}
_UR_KIND_BOX = {"apparel size": "size", "color": "color", "colour": "color", "gender": "gender", "scent": "scent",
                "shade": "shade_code"}
_UR_COLUMN_HINT = {"color": r"colou?r", "size": r"size", "flavor": r"flavou?r", "scent": r"scent|fragrance",
                   "gender": r"gender|department|target", "finish": r"finish"}
_UR_NOISE = {"small", "medium", "large", "extra", "x", "xs", "xl", "xxl", "xxxl", "xxs", "oz", "ounce", "ounces", "fl",
             "ml", "l", "liter", "liters", "lb", "lbs", "pound", "pounds", "kg", "g", "gram", "grams", "gal", "gallon",
             "count", "ct", "pack", "packs", "pk", "pcs", "pc", "piece", "pieces", "pair", "pairs", "each", "ea", "roll",
             "rolls", "tube", "tubes", "case", "box", "bundle", "size", "in", "inch", "inches"}
_UR_DROP_CACHE: dict = {}


def _ur_on(name):
    return _ur_os.getenv(name, "1").strip().lower() not in ("0", "false", "off", "no")


def _ur_drop_words():
    lex = _ur_get_lexicon()
    key = getattr(lex, "version", "")
    if key not in _UR_DROP_CACHE:
        words = set(lex.colors) | set(getattr(lex, "tones", ())) | set(_ur_gender_tokens(in_field=True))
        words |= set(lex.sizes) | set(getattr(lex, "line_filler", ())) | _UR_NOISE
        for table in (getattr(lex, "finishes", {}), getattr(lex, "types", {})):
            for phrase in table:
                words |= set(phrase.split())
        _UR_DROP_CACHE[key] = frozenset(words)
    return _UR_DROP_CACHE[key]


def _ur_related(vendor_title, vendor_brand, listing_title):
    """At least half of the vendor title's own words (brand, colors, sizes, units, numbers removed) are in the listing."""
    drop, brand_words = _ur_drop_words(), set(_ur_tokens(vendor_brand))
    core = {t for t in _ur_tokens(vendor_title)
            if len(t) >= 2 and t not in drop and t not in brand_words and not _ur_re.search(r"\d", t)}
    if not core:
        return False
    listing = set(_ur_tokens(listing_title))

    def present(t):
        return t in listing or any(len(t) >= 4 and len(x) >= 4 and (x.startswith(t) or t.startswith(x)) for x in listing)

    return sum(1 for t in core if present(t)) / len(core) >= 0.5


def _ur_scorer_kinds(scores):
    """The kinds of mismatch the scorer itself reported: ['apparel size', 'color'] ..."""
    expl = scores.get("explanation")
    text = str(expl.get("summary") if isinstance(expl, dict) else expl or "")
    kinds = [k.strip().lower() for m in _ur_re.finditer(r"mismatch cap applied \(([^)]*)\)", text, _ur_re.I)
             for k in m.group(1).split(",") if k.strip()]
    for r in scores.get("reasons") or []:
        r = str(r).lower()
        if "mismatch" in r or "conflict" in r:
            kinds.append(r.replace("_mismatch", "").replace("_conflict", "").replace("_", " ").strip())
    return kinds


def _ur_column_states(raw, box):
    """True when the vendor file has a column for this attribute with a value in it (even if the reader missed it)."""
    hint = _UR_COLUMN_HINT.get(box)
    if not hint:
        return False
    for key, value in (raw or {}).items():
        text = str(value if value is not None else "").strip().lower()
        if _ur_re.search(hint, str(key), _ur_re.I) and text not in ("", "nan", "none", "n/a", "na", "-"):
            return True
    return False


def _ur_listing_states(fields, box):
    """Does the listing really state this attribute?  A count of 1 and the gender 'unisex' say nothing."""
    entry = fields.get(box)
    if not entry:
        return False
    value = entry.get("value")
    if box == "count":
        try:
            return float(value) > 1
        except (TypeError, ValueError):
            return False
    if box == "gender":
        return str(value or "").strip().lower() not in ("unisex", "")
    return True


def _ur_shown(entry):
    return f"{entry['value']} ({_UR_SOURCE.get(entry.get('source'), entry.get('source') or '?')})"


def _ur_apply(scores, verdict, source, normalized, extracted, barcode_ok):
    vendor, listing = _ur_extract_vendor(source, extracted), _ur_extract_amazon(normalized)
    vf, af = vendor["fields"], listing["fields"]
    show = lambda f: ", ".join(f"{b.replace('_', ' ')} {_ur_shown(f[b])}" for b in _UR_NOTE if b in f) or "nothing stated"
    columns = ", ".join(str(k) for k in (source.get("raw") or {}))[:150]
    sentence = (f"Attributes - vendor row: {show(vf)}; listing: {show(af)}. Vendor file columns: {columns or 'none'}."
                if _ur_on("MATCH_ATTR_NOTES") else "")
    if _ur_on("MATCH_UNSTATED_REVIEW") and verdict in ("verified", "not_approved"):
        allowed = _ur_variant_boxes_for(listing["identity"].get("category") or vendor["identity"].get("category"))
        unstated = [b for b in _UR_STATED if _ur_listing_states(af, b) and b not in vf
                    and (b not in _UR_BY_CATEGORY or allowed is None or b in allowed)]
        boxes = _ur_compare_boxes(vf, af) if unstated else {}
        explicit = any(boxes.get(b) == "mismatch" for b in _UR_CONTRADICT) or boxes.get("model") == "match"
        # the vendor file has a column for it with a value: the vendor row DOES state it (the reader just missed it)
        in_file = any(_ur_column_states(source.get("raw"), b) for b in unstated)
        move = None
        # the vendor file has no other version of this row's product: "the listing states X, the vendor row
        # does not" cannot mean a wrong version here, so an approval stands (2026-11-30, BIOFREEZE)
        pinned = False
        try:
            from services.analytics.matching_core.matching.product_line import index_for
            index = index_for(source.get("run_id"))
            pinned = bool(index and index.sole_product(source.get("title"),
                                                       source.get("brand") or (extracted or {}).get("brand")))
        except Exception:  # noqa: BLE001
            pinned = False
        if unstated and not explicit and not in_file:
            if verdict == "verified" and not barcode_ok and not pinned:
                move = "demote"
            elif verdict == "not_approved":
                kinds = _ur_scorer_kinds(scores)
                # the scorer's own mismatch is overridden only if it is about something the vendor row does not state
                overridable = all(k in _UR_KIND_BOX and _UR_KIND_BOX[k] not in vf for k in kinds)
                vb = str(source.get("brand") or (extracted or {}).get("brand") or "")
                lb = str(normalized.get("brand") or normalized.get("manufacturer") or "")
                if (not overridable or (vb and lb and not _ur_brands_match(vb, lb))
                        or not _ur_related(source.get("title"), vb, normalized.get("title"))):
                    move = None
                else:
                    move = "rescue"
        if move:
            conf = float(scores.get("confidence_score") or 0)
            scores["confidence_score"] = min(conf, 89.0) if move == "demote" else max(conf, 55.0)
            if "verdict" in scores:
                scores["verdict"] = "review"
            if isinstance(scores.get("reasons"), list):
                scores["reasons"].append("variant_not_stated")
            verdict = "review"
            names = ", ".join(b.replace("_", " ") for b in unstated)
            sentence = (f"{sentence} Needs review: the vendor row does not state {names}, the listing does "
                        f"({', '.join(b.replace('_', ' ') + ' ' + _ur_shown(af[b]) for b in unstated)}), "
                        f"and nothing stated on both sides differs.").strip()
    expl = scores.get("explanation")
    if sentence and isinstance(expl, dict):
        expl["summary"] = f"{expl.get('summary') or ''} {sentence}".strip()
    return scores, verdict


def _score_pair_with_unstated_rule(
    source: dict[str, Any],
    normalized: dict[str, Any],
    *,
    method: str = "weighted",
    mode: str = "cpg",
    extracted: dict[str, Any] | None = None,
    sources: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    scores, verdict = _score_pair_scorer_only(
        source, normalized, method=method, mode=mode, extracted=extracted, sources=sources)
    try:
        offer, candidate = build_pair(source, normalized, extracted=extracted, sources=sources)
        barcode_ok = bool(offer.upc and candidate.upc
                          and upc_matches(normalize_upc(offer.upc), normalize_upc(candidate.upc)))
        # a matching UPC, or a part number only this row has, already pins the exact variant (same as the gate)
        variant_ok = barcode_ok or part_number_pins_variant(source, normalized)
        scores, verdict = _ur_apply(scores, verdict, source, normalized, extracted, variant_ok)
    except Exception:  # a problem here must never break scoring
        pass
    return scores, verdict


_score_pair_scorer_only = score_pair
score_pair = _score_pair_with_unstated_rule
