"""
The variant gate: ONE shared check that runs on the result of ALL THREE scorers
(weighted, cascade, classifier).  It uses the unified attribute reader, so every scorer now
checks color, clothing size, units, flavor and scent the same way, on the same boxes.
"""
from __future__ import annotations

from typing import Any

from services.analytics.matching_core.matching.attr_extract import extract_amazon, extract_vendor
from services.analytics.matching_core.matching.flags import category_check_enabled
from services.analytics.matching_core.matching.product_line import index_for
from services.analytics.matching_core.matching.lexicon import colors_relation, get_lexicon, variant_boxes_for
from services.analytics.data_cleaning.normalize import (
    candidate_brand_matches,
    candidate_brand_similarity,
    candidate_part_number,
    mpns_match,
    normalize_upc,
    part_number_in_text,
    upc_matches,
)
from services.analytics.matching_core.matching.variation import compare_boxes
from services.analytics.matching_core.models import MatchResult, Verdict

MISMATCH_CAP = 29.0     # below every scorer's review line, so a hard difference always rejects
SOFT_CAP = 89.0         # just under the approval line (90)

_LABELS = {
    "apparel_size_mismatch": "clothing size differs",
    "color_mismatch": "color differs",
    "count_mismatch": "the count printed on the package differs",
    "shade_mismatch": "shade differs",
    "flavor_mismatch": "flavor differs",
    "scent_mismatch": "scent differs",
    "color_name_differs": "color name differs (could be a synonym)",
    "variant_not_stated": "variant not stated",
    "brand_mismatch": "brand differs",
    "gender_mismatch": "men's / women's / kids differs",
    "category_far": "the product categories look unrelated",
    "product_line_mismatch": "the product line differs",
    "product_line_unsure": "the product line may differ (descriptive words differ)",
    "brand_differs_upc_ok": "brand differs although the UPC matches",
    "brand_differs_mpn_ok": "brand differs although the MPN matches",
    "size_partial": "clothing size only partly the same (like S vs XS/S)",
}

# hard reason -> the attribute box it rests on (for the "AI value never rejects alone" rule)
_REASON_BOX = {
    "apparel_size_mismatch": ("size",),
    "gender_mismatch": ("gender",),
    "color_mismatch": ("color",),
    "count_mismatch": ("count",),
    "flavor_mismatch": ("flavor",),
    "scent_mismatch": ("scent",),
    "shade_mismatch": ("shade_code", "tone"),
}

BRAND_DISAGREE_BELOW = 70      # same line the weighted scorer uses
CATEGORY_FAR = 5.0             # category distance at or above this = "unrelated" (Medical vs Automotive is 5.4)

try:
    from services.analytics.product_categorizer import ALL_CATEGORIES, category_distance
    _CATEGORIES = {c.name: c for c in ALL_CATEGORIES}
except Exception:  # noqa: BLE001 - without the categorizer these rules simply do nothing
    ALL_CATEGORIES, category_distance, _CATEGORIES = [], None, {}


def category_gap(vendor_category: Any, amazon_category: Any) -> float | None:
    """Distance between two product categories, or None when either one is unknown."""
    a, b = _CATEGORIES.get(vendor_category or ""), _CATEGORIES.get(amazon_category or "")
    if not a or not b or category_distance is None:
        return None
    return round(float(category_distance(a, b)), 1)

_VARIANT_BOXES = ("color", "size", "flavor", "scent")


def _brand_conflict(
    vendor_brand: Any,
    amazon_brand: Any,
    amazon_manufacturer: Any = None,
) -> bool:
    """True only when BOTH sides state a brand and they are clearly different brands.
    A match in either Amazon identity field counts as agreement."""
    if not vendor_brand or not (amazon_brand or amazon_manufacturer):
        return False
    if candidate_brand_matches(vendor_brand, amazon_brand, amazon_manufacturer):
        return False
    return candidate_brand_similarity(
        vendor_brand, amazon_brand, amazon_manufacturer,
    ) < BRAND_DISAGREE_BELOW


def _rests_on_ai(reason: str, vendor: dict[str, dict], amazon: dict[str, dict]) -> bool:
    """True when the box behind a hard reason was read only from the AI-expanded title on either side."""
    return any((vendor.get(b) or {}).get("soft") or (amazon.get(b) or {}).get("soft")
               for b in _REASON_BOX.get(reason, ()))


def _amazon_field_only(reason: str, amazon: dict[str, dict]) -> bool:
    """True when the Amazon side of a flavor/scent reason was read ONLY from Amazon's own data
    field, not from the listing title.  Those fields are often wrong (a honey listing whose flavor
    field says 'Pineapple'), so alone they send the pair to Review, never to rejection (2026-12-09)."""
    if reason not in ("flavor_mismatch", "scent_mismatch"):
        return False
    for b in _REASON_BOX.get(reason, ()):
        box = amazon.get(b) or {}
        if not box:
            continue
        sources = {box.get("source"), *(x.get("source") for x in box.get("also") or [])}
        if "title" not in sources:
            return True
    return False


def gate_from_boxes(vendor: dict[str, dict], amazon: dict[str, dict],
                    barcode_confirmed: bool = False, brand_conflict: bool = False,
                    categories: dict[str, str] | None = None,
                    line_conflict: str | None = None, line_strong: bool = True,
                    variant_confirmed: bool | None = None,
                    mpn_confirmed: bool = False,
                    pack_explained: bool = False) -> dict[str, Any]:
    """variant_confirmed: the exact variant is proven (a matching UPC, or a part number that only one row of the
    vendor file has); then "the listing states X, the vendor row does not" is no reason to hold the pair back."""
    if variant_confirmed is None:
        variant_confirmed = barcode_confirmed
    boxes = compare_boxes(vendor, amazon)
    vendor_category = (categories or {}).get("vendor") or ""
    amazon_category = (categories or {}).get("amazon") or ""
    # Amazon's category is the stronger signal (it uses the sales-rank category); fall back to the vendor's
    allowed = variant_boxes_for(amazon_category or vendor_category)       # None = every box can vary
    gap = category_gap(vendor_category, amazon_category)
    hard: list[str] = []
    soft: list[str] = []
    open_boxes: list[str] = []
    if brand_conflict:
        if barcode_confirmed:
            soft.append("brand_differs_upc_ok")
        elif mpn_confirmed:
            soft.append("brand_differs_mpn_ok")
        else:
            hard.append("brand_mismatch")
    if line_conflict and not barcode_confirmed:
        # a different product LINE ("Sport" vs "Run", "Crew" vs "Mini-Crew"): see product_line.py.
        # Only a line NAME rejects; when only descriptive words differ it is a question for a person.
        (hard if line_strong else soft).append("product_line_mismatch" if line_strong else "product_line_unsure")
    if boxes.get("size") == "mismatch":
        hard.append("apparel_size_mismatch")
    elif boxes.get("size") == "partial" and not barcode_confirmed:
        soft.append("size_partial")
    if boxes.get("gender") == "mismatch":
        hard.append("gender_mismatch")
    if boxes.get("color") == "mismatch":
        # two known base colors that share nothing (black vs steel->gray) is a solid difference;
        # a color name the word library cannot place (poseidon) only goes to review
        if colors_relation(vendor["color"]["value"], amazon["color"]["value"]) == "different":
            hard.append("color_mismatch")
        elif not variant_confirmed:
            # an unplaceable color word is a question for a person - unless the exact variant is already proven
            # (matching barcode, unique part number, or the file's only product of its kind)
            soft.append("color_name_differs")
    if boxes.get("units") == "mismatch":
        if pack_explained:
            # the pack module is SURE the listing is N of the vendor's item (its title and fields
            # agree, or a person confirmed it): the count difference IS the pack, not a conflict
            # (Cencora 2026-12-07: consistent 4-packs were parked at 35 or rejected at 29)
            boxes["units"] = "pack_explained"
        else:
            hard.append("count_mismatch")
    # flavor / scent / shade only count in product categories where they can really vary
    if boxes.get("flavor") == "mismatch" and (allowed is None or "flavor" in allowed):
        hard.append("flavor_mismatch")
    if boxes.get("scent") == "mismatch" and (allowed is None or "scent" in allowed):
        hard.append("scent_mismatch")
    if ("shade" in allowed if allowed is not None else True) and (
            boxes.get("shade_code") == "mismatch" or boxes.get("tone") == "mismatch"):
        hard.append("shade_mismatch")
    # a flavor/scent that exists only in Amazon's data field (not in the listing title) never rejects
    # on its own: those fields are often junk, so the difference is a question for a person
    field_only = [r for r in hard if _amazon_field_only(r, amazon)]
    if field_only:
        hard = [r for r in hard if r not in field_only]
        soft.extend(r for r in field_only if r not in soft)
    # an AI-derived value (unabbreviation agent) never rejects on its own: such a difference needs a person
    ai_only = [r for r in hard if _rests_on_ai(r, vendor, amazon)]
    if ai_only:
        hard = [r for r in hard if r not in ai_only]
        soft.extend(r for r in ai_only if r not in soft)
    if not variant_confirmed:                      # a confirmed UPC / unique part number pins the exact variant
        open_boxes = [b for b in _VARIANT_BOXES
                      if amazon.get(b) and not vendor.get(b) and (allowed is None or b in allowed)
                      # menthol is in nearly every cooling product: a listing saying it while the vendor row
                      # does not is no open question (a real contradiction, non-menthol, still counts)
                      and not (b == "scent" and str(amazon[b].get("value")) == "menthol")]
        if open_boxes:
            soft.append("variant_not_stated")
        if category_check_enabled() and gap is not None and gap >= CATEGORY_FAR:
            soft.append("category_far")
    return {"hard": hard, "soft": soft, "boxes": boxes, "open": open_boxes,
            "ai_only": ai_only,
            "lexicon": get_lexicon().version,
            "categories": {"vendor": vendor_category, "amazon": amazon_category, "gap": gap},
            "line": line_conflict}


def gate_for_pair(source: dict, normalized: dict, extracted: dict | None,
                  barcode_confirmed: bool = False,
                  pack_explained: bool = False) -> dict[str, Any] | None:
    """For the analytics pipeline: source = the vendor row dict (title, brand, raw columns),
    normalized = the Amazon item, extracted = the saved AI fields.  Never raises."""
    try:
        v, a = extract_vendor(source, extracted), extract_amazon(normalized)
        conflict = _brand_conflict(
            source.get("brand") or (extracted or {}).get("brand"),
            normalized.get("brand"),
            normalized.get("manufacturer"),
        )
        categories = {"vendor": v["identity"].get("category"), "amazon": a["identity"].get("category")}
        line, strong = None, True
        # the same part number (like the same UPC) is the product's own code: the title wording does not matter
        vendor_part = source.get("mpn") or source.get("itemid")
        part_number_ok = (mpns_match(vendor_part, candidate_part_number(normalized))
                          or part_number_in_text(vendor_part, normalized.get("title")))
        index = index_for(source.get("run_id"))              # the vendor file's own line vocabulary
        if index and not barcode_confirmed and not part_number_ok:
            line, strong = index.assess(source.get("title"),
                                        source.get("brand") or (extracted or {}).get("brand"),
                                        normalized.get("title"))
        variant_ok = (barcode_confirmed or (part_number_ok and part_number_pins_variant(source, normalized))
                      or bool(index and index.sole_product(source.get("title"),
                                                           source.get("brand") or (extracted or {}).get("brand"))))
        return gate_from_boxes(v["fields"], a["fields"], barcode_confirmed, conflict, categories, line, strong,
                               variant_confirmed=variant_ok, mpn_confirmed=part_number_ok,
                               pack_explained=pack_explained)
    except Exception:  # noqa: BLE001 - a failure here must never break a run
        return None


def part_number_pins_variant(source: dict, normalized: dict) -> bool:
    """The listing has this row's part number, and only ONE row of the vendor file has that number: then the
    number names one exact variant (like a UPC), so "the listing states X, the vendor row does not" is no reason
    to hold the pair back.  (Morakniv: one item number per color.  Injinji's style number is shared by every
    size, so it never counts there.)"""
    vendor_part = source.get("mpn") or source.get("itemid")
    if not (mpns_match(vendor_part, candidate_part_number(normalized))
            or part_number_in_text(vendor_part, normalized.get("title"))):
        return False
    index = index_for(source.get("run_id"))
    return bool(index) and index.part_number_unique(vendor_part)


def gate_for_models(offer, candidate) -> dict[str, Any] | None:
    """For the eval script and other callers that only have Offer / Candidate objects."""
    try:
        raw = {k: v for k, v in (offer.attributes or {}).items() if isinstance(v, (str, int, float))}
        v = extract_vendor(
            {"title": offer.title or offer.raw_text or "", "brand": offer.brand or "", "raw": raw}, None
        )
        attrs = {k: (v[0] if isinstance(v, (list, tuple)) and v else v)
                 for k, v in (candidate.attributes or {}).items()}
        item = {"title": candidate.title or "", "brand": candidate.brand or "", "attributes": attrs}
        for key in ("unit_count", "unit_count_type", "number_of_items", "item_package_quantity",
                    "flavor", "scent", "style", "item_form"):
            if key in attrs:
                item[key] = attrs[key]
        a = extract_amazon(item)
        confirmed = bool(offer.upc and candidate.upc
                         and upc_matches(normalize_upc(offer.upc), normalize_upc(candidate.upc)))
        categories = {"vendor": v["identity"].get("category"), "amazon": a["identity"].get("category")}
        line, strong = None, True
        part_number_ok = mpns_match(offer.mpn, candidate.mpn)
        index = None if (confirmed or part_number_ok) else index_for("eval")
        if index:
            line, strong = index.assess(offer.title or offer.raw_text, offer.brand, candidate.title)
        return gate_from_boxes(
            v["fields"], a["fields"], confirmed,
            _brand_conflict(offer.brand, candidate.brand, candidate.manufacturer),
            categories, line, strong,
            mpn_confirmed=(
                mpns_match(offer.mpn, candidate.mpn)
                or part_number_in_text(offer.mpn, candidate.title)
            ),
        )
    except Exception:  # noqa: BLE001
        return None


def _copy(result: MatchResult, **changes: Any) -> MatchResult:
    if hasattr(result, "model_copy"):
        return result.model_copy(update=changes)
    return result.copy(update=changes)


def apply_gate(result: MatchResult, gate: dict[str, Any] | None) -> MatchResult:
    """Return the scorer's result, blocked or downgraded when the gate found a difference."""
    if not gate or not (gate["hard"] or gate["soft"]):
        return result
    reasons = list(result.reasons)
    for reason in gate["hard"] + gate["soft"]:
        if reason not in reasons:
            reasons.append(reason)
    if gate["hard"]:
        return _copy(result, confidence=min(float(result.confidence), MISMATCH_CAP),
                     verdict=Verdict.REJECTED, reasons=reasons)
    if "brand_differs_mpn_ok" in gate["soft"]:
        return _copy(
            result,
            confidence=min(max(float(result.confidence), 35.0), SOFT_CAP),
            verdict=Verdict.REVIEW,
            reasons=reasons,
        )
    if result.verdict is Verdict.VERIFIED:
        return _copy(result, confidence=min(float(result.confidence), SOFT_CAP),
                     verdict=Verdict.REVIEW, reasons=reasons)
    return _copy(result, reasons=reasons)


def describe_gate(gate: dict[str, Any] | None) -> str:
    """One plain sentence for the explanation shown next to the score."""
    if not gate:
        return ""
    if gate["hard"]:
        parts = []
        for r in gate["hard"]:
            if r == "product_line_mismatch" and gate.get("line"):
                parts.append(f"the product line differs ({gate['line']})")
            elif r == "product_line_unsure" and gate.get("line"):
                parts.append(f"the product line may differ ({gate['line']}); only descriptive words differ")
            else:
                parts.append(_LABELS[r])
        return "Variant check: " + ", ".join(parts) + " - rejected."
    if gate["soft"]:
        parts = []
        for r in gate["soft"]:
            if r == "variant_not_stated" and gate.get("open"):
                parts.append("the listing states " + ", ".join(gate["open"]) + " but the vendor row does not")
            elif r in (gate.get("ai_only") or []):
                parts.append(_LABELS[r] + " (only the AI-expanded title says so)")
            else:
                parts.append(_LABELS[r])
        return "Variant check: " + "; ".join(parts) + " - not auto-approved, needs review."
    return ""