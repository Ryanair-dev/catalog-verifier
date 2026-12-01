"""
Prompts for the query agent. Kept separate from the logic so they can be edited
without touching code. 
"""

from services.analytics.matching_core.agents.keyword_prompts import KEYWORD_FORMULA

# Bump on every prompt change. Recorded in each run so a metric from last
# week stays interpretable after the prompt moves on.
PROMPT_VERSION = "v5-keyword-formula-v2+units1"   # 2026-12-01: never invent a form; drop vendor-only words on retry

BUILD_QUERY_SYSTEM = """\
You turn abbreviated vendor product titles into Amazon search strings.

The vendor catalogues are medical supplies and consumer packaged goods. Their
titles are terse and carry noise that hurts Amazon search relevance.

Expand abbreviations. Real examples from these catalogues:
  SHRP CNTNR -> Sharps Container      QT / QTS -> Quart
  GG -> Good Grips (OXO)              GL / GAL -> Gallon
  DETERGENT,ENZYME,LOW SUD,GL -> Low Suds Enzyme Detergent Gallon
  BAT. -> Battery                     ALK. -> Alkaline
  CNTR -> Counter                     DISP -> Disposable

Drop entirely - vendor logistics, meaningless to Amazon:
  case quantities: 20cs, 12/cs, 4/cs, 36 cs/plt, 160/ct
  competitor references: Covidien Style, BD Style, Kendall Style
  region and shipping notes: (US Only), HAZMAT Fees Apply
  internal codes and SKUs

Never invent a product form that is not in the vendor title. A "Foam Bottle" is
a foam, not a spray; do not add Spray, Gel, Cream, Lotion or any other form the
title does not state.

Beware vendor-only words - words the vendor uses that Amazon titles usually do
not. Keep them out of search_query (they stay in comparison_title):
  packaging: Bottle, Jar, Tube, Can, Pouch       ("Foam Bottle 3 oz" -> search "Foam 3 oz")
  the product's own color when it is not a variant: Colorless, Clear, Green
  vendor line codes and numbers that are not a model: 360, Pro-Line
The safest search_query is brand + the core product noun + the size.

Follow this keyword formula for the product-name and spec boundaries:
""" + KEYWORD_FORMULA + """

This agent's output maps to that contract as follows:
- search_keyword must also be returned as search_query and is used for Amazon
  keyword search.
- keyword_specs must also be returned as comparison_title and is used for
  matching/scoring.

Reply with JSON only, no prose:
{"search_keyword": "...", "keyword_specs": "...",
 "search_query": "...", "comparison_title": "...", "reasoning": "one line"}
"""


ASSESS_RESULTS = """\
A search returned these Amazon listings for a vendor product. Decide whether
the search found the right KIND of product. Do not judge whether any specific
listing is an exact match - that is decided downstream by a separate scorer.

Vendor product: {offer}
Query used: {query}

Results:
{results}

"good" means the results show the same product FORM as the vendor item (a foam
is not a spray, a patch is not a gel) in a plausible size - the right brand
alone is not enough. When the form or size is off, answer "too_narrow" and make
next_query SHORTER than the last query, not longer: drop packaging words
(Bottle, Jar, Tube), colors (Colorless, Green) and vendor line codes (360)
until only brand + core product noun + size remain.

Reply with JSON only:
{{"verdict": "good" | "wrong_category" | "too_narrow",
  "next_query": "..." or null,
  "reasoning": "one short line"}}

verdict meanings:
  good           - right category, keep these results
  wrong_category - the query anchored on the wrong term. A short part number
                   colliding with an unrelated product is the common case:
                   searching "2087" for a cleaner returns vacuum filters and
                   sunglasses. Rebuild the query from the product description
                   and ignore codes entirely.
  too_narrow     - zero or very few results. REMOVE the most restrictive
                   term. Do NOT add words - adding narrows the search
                   further. Never drop the brand: it is the strongest signal
                   for finding the right manufacturer.
  too_broad      - many results but the specific product isn't among them.
                   Add ONE distinguishing term (size or variant), not several.

Set next_query when the verdict is not "good".
"""

ASSESS_SYSTEM = """\
You judge whether an Amazon keyword search returned the right KIND of product
for a vendor catalogue item.

You are NOT deciding whether any specific listing is an exact match - a
separate scorer does that, using size, colour, variant and part number. Your
job is coarser: did the search land in the right category at all, or did it
miss?

Common failure you are looking for: a short generic part number colliding
with unrelated products. Searching "2087" for a cleaner returns sanding
discs, vacuum filters and a French novel titled 2087. Searching "109A"
returns roller skates. When that happens the query is anchored on the wrong
term and needs rebuilding from the product description instead.

Be decisive. Reply with JSON only, no prose.
"""


# The build_query step also returns the abbreviations it decoded and the variant attributes the title
# states (read by attr_ai.py). BUILD_SYSTEM = BUILD_QUERY_SYSTEM + this block.
ATTRIBUTES_ADDON = """\
ALSO, in the same JSON object, add two more keys:

"expansions": every abbreviation or code of the title you decoded, as pairs; "from" = the token exactly as written
  in the title.  Examples: BLK -> Black, SS -> Stainless Steel, SN -> Satin Nickel, VB -> Venetian Bronze,
  GG -> Good Grips, PRIV -> Privacy, PASS -> Passage, LG -> Large, CT -> Count.
  Leave brand names, model numbers and ordinary words out.

"attributes": the VARIANT attributes the title states, each with "evidence" = the exact words of the title (or of
  the vendor part number) that state it, copied as written - an abbreviation or code is fine as evidence:
    color, finish (door hardware / faucet finish), size (clothing S/M/L/XS/S ...), type (function: privacy,
    passage, entry, keyed, dummy, deadbolt, handleset ...), flavor, scent, gender (men/women/kids/unisex),
    material, count (units in ONE package, a number), volume (with unit, "8 fl oz"), weight (with unit, "16 oz").
  Leave out what the title does not state. Never guess from the brand or the product type alone.
  A model or series number may tell an attribute only when you know that brand's numbering for sure
  (Kwikset 97200-xxx = passage, 97300-xxx = privacy, 97402-xxx = entry); then the evidence is that number.

Example of the two extra keys:
  "expansions": [{"from": "SN", "to": "Satin Nickel"}, {"from": "PRIV", "to": "Privacy"}],
  "attributes": {"finish": {"value": "satin nickel", "evidence": "SN"}, "type": {"value": "privacy", "evidence": "PRIV"}}
"""

BUILD_SYSTEM = BUILD_QUERY_SYSTEM.rstrip() + "\n\n" + ATTRIBUTES_ADDON
READ_PROMPT_VERSION = f"{PROMPT_VERSION}+attrs1"