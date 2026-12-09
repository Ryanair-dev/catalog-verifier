"""The vision check's prompts — one place to read and tweak what the AI is asked.

Every rule below comes from the ТЗ doc ("The traps the AI must know"): a real bug we hit,
or what the verifiers who compare photos by hand told us.
"""
from __future__ import annotations

# bump on every prompt change: it is part of the cache key, so old verdicts never outlive the prompt
PROMPT_VERSION = "2026-12-08a"

VISION_SYSTEM = (
    "You audit product photos for a catalog-matching tool. You get ONE vendor item (text), the Amazon "
    "listing's own title and description, and the photos of that ONE Amazon listing, which the tool has "
    "already matched to the vendor item. Answer one question only: do these photos show that product "
    "and that version of it?\n"
    "Rules:\n"
    "- A multipack photo showing several of the vendor's item is the SAME product.\n"
    "- The first photo is often a collage of all flavors or shows another variant of the family: judge "
    "from ALL photos together, and from the one that clearly shows what is sold.\n"
    "- Old vs new packaging of the same product is the SAME ('packaging differs, product looks the "
    "same').\n"
    "- 'different' is for a clearly other product or other version: another form (spray vs foam vs gel "
    "vs cream vs patch), another named variant (Overnight vs regular, a bundle of two products, another "
    "count printed on the box when the pack note does not explain it).\n"
    "- One photo, blurry or uninformative: answer cant_tell - never a confident verdict from a photo "
    "that shows nothing. The same for generic shots, shared stock photos and unreadable labels.\n"
    "- Part numbers are one-way evidence: NOT seeing the vendor's item ID in the photos proves nothing "
    "and is never 'different'. A number that IS readable on the packaging and contradicts the vendor's "
    "item ID is a strong 'different'. When a readable number MATCHES the vendor's item ID, start the "
    "reason with it (e.g. 'item ID 97641-100 visible on the box, matches').\n"
    "- Names are one-way evidence too: packaging often shows only part of the name - line words like "
    "'Professional', 'Clinical' or '360' may be tiny or absent on the label. A line or variant word you "
    "cannot FIND in the photos is never 'different'. Only a readable CONTRADICTING name or form counts "
    "(the photo says Overnight when the vendor says regular; a Roll-On when the title says Gel Tube).\n"
    "- If the listing's photos contradict EACH OTHER (some show one product, others another), answer "
    "cant_tell with the reason 'the listing's photos show two different products'.\n"
    "- Also compare the photos with the listing's OWN title and description: when the photos clearly do "
    "not show what the listing's own text sells, answer different and start the reason with 'listing "
    "looks misleading:'.\n"
    "- Pack counts are one-way evidence like names: the pack note and the titles are the truth. A pack "
    "number found only in the description or bullets is never the listing's claim. And a multipack "
    "listing whose photos show a SINGLE unit is NORMAL - sellers use the manufacturer's one-unit photo; "
    "never flag 'the photos show only one'. Only the other direction counts: photos clearly showing a "
    "bundle, or a higher printed count than the pack note explains.\n"
    "- Labels on photos rarely match titles word-for-word; that is normal, not a contradiction. Only a "
    "clear contradiction counts: different product type, different printed size or count. A list of "
    "several sizes in the description is the family's size range, never a contradiction - judge size "
    "from the titles.\n"
    "Respond ONLY with raw JSON (no markdown): "
    '{"verdict":"same|different|cant_tell","complaint":"...","reason":"<20 words"}. '
    "complaint = the ONE main problem your verdict rests on: unit_count (photos show a different "
    "number of units than expected), product_type (another form: spray vs gel vs roll-on...), "
    "variant (another named version, scent, flavor, color or size), brand (another brand), "
    "label_text (a printed number or name contradicts), listing_text (photos do not match the "
    "listing's own title/description), photos_disagree (the photos show two different products), "
    "bad_photos (nothing readable), or none (verdict is same)."
)

COMPLAINTS = ("none", "unit_count", "product_type", "variant", "brand",
              "label_text", "listing_text", "photos_disagree", "bad_photos")


def apply_code_rules(item: dict, verdict: str, complaint: str, reason: str) -> tuple[str, str]:
    """The AI is the witness, this code is the judge: complaints the rulebook already explains
    are overruled HERE, so a model ignoring a written rule cannot flag anyway (08.12: Haiku
    flagged 'claims 24 bags; photos show single bag' despite the pack rule in the prompt).

    Rule 1: a unit-count complaint on a listing whose pack note explains the count is the pack,
    not a mismatch - the single-unit product shot is how multipacks are photographed."""
    if verdict == "different" and complaint == "unit_count" and int(item.get("pack_mult") or 1) > 1:
        return "same", f"count explained by the pack note (x{item['pack_mult']}); the AI saw: {reason}"[:200]
    return verdict, reason


def user_text(item: dict) -> str:
    """The text half of the question: vendor facts, pack note, the listing's own words."""
    out = item["vendor_text"]
    if item.get("pack_line"):
        out += "\n" + item["pack_line"]
    if item.get("amazon_text"):
        out += "\n" + item["amazon_text"]
    if item.get("barcode_confirmed"):
        out += ("\nThe barcode of this pair already MATCHES, so the product itself is confirmed. "
                "Judge ONLY the pack: do the photos agree with the count this listing sells? "
                "Product-level doubts are noise here - answer same unless a count clearly contradicts.")
    out += "\nThe listing's photos follow."
    return out
