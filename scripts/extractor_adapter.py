"""
extractor_adapter.py: lets build_ner_dataset.py compare Haiku's labels with the current extractor.

Put it next to the script (scripts/ner/extractor_adapter.py) and run from the repo root:

    python scripts/ner/build_ner_dataset.py exports/*.xlsx --extractor scripts.ner.extractor_adapter:extract_for_ner

Two functions:
  extract_for_ner(title) -> what attr_extract.extract_vendor reads from the title ALONE
                            (no vendor columns, no AI fields), in the shape the script expects.
  size_values(text)      -> turns one of Haiku's SIZE spans into the extractor's own units, so both
                            sides are compared the same way: "8 fl oz" -> "ml:236.6", "Medium" -> "size:M".

Not compared on purpose:
  BRAND  - the extractor takes the brand from the vendor's brand column, not from the title.
  model, finish, type, shade, tone, gender - no NER label for them (yet).
"""
from __future__ import annotations

from services.analytics.matching_core.matching import attr_extract as ax


def _value(fields: dict, key: str):
    box = fields.get(key)
    return box.get("value") if isinstance(box, dict) else None


def _size_keys(garment, volume_ml, weight_g) -> list[str]:
    out = []
    if garment:
        out.append(f"size:{garment}")
    if volume_ml:
        out.append(f"ml:{round(float(volume_ml), 1)}")
    if weight_g:
        out.append(f"g:{round(float(weight_g), 1)}")
    return out


def extract_for_ner(title: str) -> dict:
    fields = ax.extract_vendor({"title": title})["fields"]
    return {
        "size": _size_keys(_value(fields, "size"), _value(fields, "volume_ml"), _value(fields, "weight_g")),
        # "4 Pack" is a 'bundle' in the extractor (count OR pack); Haiku's rules call it PACK
        "pack": [v for v in (_value(fields, "pack"), _value(fields, "bundle")) if v],
        "count": _value(fields, "count"),
        "color": _value(fields, "color"),
        "flavor": _value(fields, "flavor"),
        "scent": _value(fields, "scent"),
    }


def size_values(text: str) -> list[str]:
    # private helpers of attr_extract: the same converters the extractor itself uses
    return _size_keys(ax._garment(text), ax._volume_ml(text), ax._weight_g(text))