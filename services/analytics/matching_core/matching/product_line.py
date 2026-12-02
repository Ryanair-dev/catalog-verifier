"""
The product-line check.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections import defaultdict
from functools import lru_cache
from typing import Any, Iterable

from services.analytics.matching_core.matching.attr_extract import _tokens
from services.analytics.matching_core.matching.lexicon import gender_tokens, get_lexicon

_SIZE_WORDS = {"small", "medium", "large", "extra", "x", "xs", "xl", "xxl", "xxxl", "xxs"}
_UNIT_WORDS = {"oz", "ounce", "ounces", "fl", "ml", "l", "liter", "liters", "litre", "lb", "lbs", "pound", "pounds",
               "kg", "g", "gram", "grams", "gal", "gallon", "count", "ct", "pack", "packs", "pk", "pcs", "pc",
               "piece", "pieces", "pair", "pairs", "each", "ea", "roll", "rolls", "tube", "tubes", "vial", "vials",
               "sachet", "sachets", "case", "box", "bundle", "size", "in", "inch", "inches",
               # packaging, like "tube": Amazon titles often leave it out ("Cream Jar" -> "Pain Relief Cream")
               "jar", "bottle", "can", "tub", "pouch", "packet", "packette"}
# 2026-11-30 (BIOFREEZE offer: 17 correct multipack listings rejected as "another product line"):
_LAYOUT = re.compile(r"\d+(?:[.,]\d+)?(?:x\d+)*[a-z]{0,3}")   # "24", "3oz", and a case layout "8x3", "12x12"
_ROLL_ON = re.compile(r"\broll[\s-]+on\b", re.I)              # "Roll-On" is one product word, not "roll" + "on"
CACHE_SECONDS = 300


@lru_cache(maxsize=4)
def _drop_words(version: str) -> frozenset[str]:
    lex = get_lexicon()
    return frozenset(set(lex.colors) | set(lex.tones) | set(gender_tokens(in_field=True)) | set(lex.sizes)
                     | set(lex.line_filler) | _SIZE_WORDS | _UNIT_WORDS)


def _singular(word: str) -> str:
    """'patches' -> 'patch', 'jars' -> 'jar', 'batteries' -> 'battery' (so a plural is the same line word)."""
    if len(word) <= 3 or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "zes", "sses")):
        return word[:-2]
    return word[:-1] if word.endswith("s") else word


def line_tokens(title: Any, brand: Any = "") -> frozenset[str]:
    """The words of a title that name the product line (variant, brand, unit, packaging and filler words,
    numbers and case layouts like "8x3" removed; plurals made singular; "roll-on" kept as one word)."""
    drop = _drop_words(get_lexicon().version)
    brand_words = set(_tokens(brand))
    out = []
    for t in _tokens(_ROLL_ON.sub("rollon", str(title or ""))):
        if len(t) < 2 or t in brand_words or _LAYOUT.fullmatch(t):
            continue
        t = _singular(t)
        if t in drop or t in brand_words:
            continue
        out.append(t)
    return frozenset(out)


def _unglue(words: frozenset[str], vocab: set[str]) -> frozenset[str]:
    """Split a word that is two line words glued together, the way "UltraFlex" is already split by its capitals:
    Amazon's "Ultraflex" -> "ultra" + "flex" when both are line words of the vendor file."""
    out = set()
    for w in words:
        if w not in vocab:
            parts = next(((w[:i], w[i:]) for i in range(2, len(w) - 1) if w[:i] in vocab and w[i:] in vocab), None)
            if parts:
                out.update(parts)
                continue
        out.add(w)
    return frozenset(out)


def _part_key(part: Any) -> str:
    """A part number in one comparable form ('M-13216', 'm13216' and '13216' all -> '13216')."""
    from services.analytics.data_cleaning.normalize import _without_letter_prefix, base_mpn
    base = base_mpn(str(part or ""))
    return _without_letter_prefix(base) or base


def _leader(title: Any, tokens: frozenset[str]) -> str | None:
    """The first line word of a title, in title order: its line name ('Companion', 'Eldris', 'Run' ...).
    Read the same way as line_tokens ("Roll-On" -> "rollon", plurals singular)."""
    for t in _tokens(_ROLL_ON.sub("rollon", str(title or ""))):
        t = _singular(t)
        if t in tokens:
            return t
    return None


def _brand_key(brand: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(brand or "").lower())


def _ordered(words: Iterable[str], title: Any) -> str:
    """The words in the order they appear in the title (for a readable sentence)."""
    wanted, seen, out = set(words), set(), []
    for t in _tokens(title):
        if t in wanted and t not in seen:
            seen.add(t)
            out.append(t)
    return " ".join(out) or " ".join(sorted(wanted))


def _initial_runs(tokens: list[str]) -> list[tuple[str, list[str]]]:
    """(initials, words) for every run of 2-4 consecutive words: ['good', 'grips'] -> ('gg', ['good', 'grips'])."""
    out = []
    for i in range(len(tokens)):
        for j in range(i + 2, min(i + 4, len(tokens)) + 1):
            words = tokens[i:j]
            out.append(("".join(w[0] for w in words), words))
    return out


def _abbreviation_cover(v_only: set[str], a_only: set[str], vendor_title: Any,
                        amazon_title: Any) -> tuple[set[str], set[str], bool]:
    """Remove from both sides what an abbreviation explains: vendor 'gg' vs listing 'good grips' (or the reverse)."""
    v_only, a_only = set(v_only), set(a_only)
    used = False
    for initials, words in _initial_runs(_tokens(amazon_title)):     # vendor 'gg', listing 'good grips'
        if initials in v_only:
            v_only.discard(initials)
            a_only -= set(words)
            used = True
    for initials, words in _initial_runs(_tokens(vendor_title)):     # vendor 'good grips', listing 'gg'
        if initials in a_only:
            a_only.discard(initials)
            v_only -= set(words)
            used = True
    return v_only, a_only, used


def _looks_like_bundle(title: Any, leaders: set[str]) -> bool:
    """A listing that adds ANOTHER product with "+" ("Pain Relief Cream + Overnight Cream"), or says bundle / kit /
    combo / variety. A "+" between ingredients ("4% Lidocaine + 1% Menthol") is not a bundle."""
    text = _ROLL_ON.sub("rollon", str(title or "")).lower()
    if re.search(r"\b(?:bundle|kit|combo|variety|assorted)\b", text):
        return True
    for after in re.findall(r"\+\s*([^+]{0,40})", text):
        words = [_singular(t) for t in _tokens(after) if not re.fullmatch(r"\d+%?", t)][:1]   # "+ Overnight", not "+ 1% Menthol Patches"
        if any(w in leaders for w in words):
            return True
    return False


class LineIndex:
    """The line vocabulary and the line signatures of one vendor file, per brand."""

    def __init__(self, rows: Iterable[tuple]) -> None:
        """rows = (brand, title), (brand, title, part number) or (brand, title, part number, upc) of the vendor rows.
        A row with no part number and no UPC in a file where most rows have one is a section header
        ("Pain Management") and is left out: its words are not product lines."""
        rows = list(rows)
        with_id = [r for r in rows if any(str(x or "").strip() for x in r[2:4])]
        if len(with_id) >= 0.8 * len(rows):
            rows = with_id
        self.vocab: dict[str, set[str]] = defaultdict(set)
        self.signatures: dict[str, set[frozenset[str]]] = defaultdict(set)
        self.leaders: dict[str, set[str]] = defaultdict(set)      # line names: the first line word of each title
        self.part_counts: dict[str, int] = defaultdict(int)       # part number -> rows of the file that carry it
        # line signature -> the products (UPC, else title) that have it: >1 = siblings that differ only by
        # color / count / size, which the line words cannot tell apart
        self.sig_products: dict[str, dict[frozenset[str], set[str]]] = defaultdict(lambda: defaultdict(set))
        for row in rows:
            brand, title = row[0], row[1]
            part = _part_key(row[2] if len(row) > 2 else "")
            if part:
                self.part_counts[part] += 1
            tokens = line_tokens(title, brand)
            if tokens:
                key = _brand_key(brand)
                self.vocab[key] |= tokens
                self.signatures[key].add(tokens)
                ident = re.sub(r"\D", "", str(row[3] if len(row) > 3 else "") or "").lstrip("0") or str(title)
                self.sig_products[key][tokens].add(ident)
                lead = _leader(title, tokens)
                if lead:
                    self.leaders[key].add(lead)

    def assess(self, vendor_title: Any, vendor_brand: Any, amazon_title: Any) -> tuple[str | None, bool]:
        """(sentence, strong): the sentence when the listing may be a different product line, else None.
        strong = the evidence is a line name (hard reject); weak = only descriptive words differ (Review)."""
        key = _brand_key(vendor_brand)
        vocab = self.vocab.get(key)
        if not vocab:
            return None, False
        v = _unglue(line_tokens(vendor_title, vendor_brand), vocab)
        a = _unglue(line_tokens(amazon_title, vendor_brand), vocab) & vocab   # only words this catalog uses as line words
        if not v or not a:
            return None, False
        v_only, a_only, abbreviated = _abbreviation_cover(v - a, a - v, vendor_title, amazon_title)
        if v_only and a_only:
            names = a_only & self.leaders.get(key, set())            # the listing names ANOTHER row's line name
            return (f"vendor row says {_ordered(v_only, vendor_title)}; "
                    f"the listing says {_ordered(a_only, amazon_title)}"), bool(names)
        if not abbreviated and a != v and a in self.signatures[key]:   # the listing is exactly ANOTHER row's line
            # strong only when the listing names a word this row does not have; a listing that only leaves out
            # one of this row's words ("Roll-On" for "Professional Roll-On") could be either row: Review
            return (f"the listing is the '{_ordered(a, amazon_title)}' line, "
                    f"the vendor row is '{_ordered(v, vendor_title)}'"), not a <= v
        return None, False

    def only_best_fit(self, vendor_title: Any, vendor_brand: Any, amazon_title: Any,
                      variant_confirmed: bool = False) -> bool:
        """True when the listing names this row's product line and no other line of the file fits it as well:
        all of this row's line words are in the listing, and every other row whose line words are all in the
        listing has fewer of them (or the same ones). "Cream Jar" fits "Pain Relief Cream, Menthol (2 Pack)";
        it does not fit "Overnight Cream" (the "Overnight Cream Jar" row fits better), and "Gel Tube" does not
        fit "Roll-On ... Menthol Gel" (the "Roll-On" row fits just as well).  Used to trust a title that the
        fuzzy score finds too different because Amazon adds a long list of uses (2026-11-30, BIOFREEZE).
        Rows with the same line words (siblings: Large Patch 5 / 12 ct, Gel Tube Green / Colorless) only fit when
        variant_confirmed: the variant check confirmed the count, color or size the siblings differ in."""
        key = _brand_key(vendor_brand)
        vocab = self.vocab.get(key)
        own = line_tokens(vendor_title, vendor_brand)
        if not vocab or not own:
            return False
        listing = _unglue(line_tokens(amazon_title, vendor_brand), vocab) & vocab
        if not own <= listing:
            return False
        if len(self.sig_products[key].get(own, ())) > 1 and not variant_confirmed:
            return False              # siblings (Gel Tube Green / Colorless, Large Patch 5 / 12 ct): words can't pick
        if _looks_like_bundle(amazon_title, self.leaders.get(key, set())):
            return False
        fitting = [sig for sig in self.signatures[key] if sig and sig <= listing]
        if not fitting:                     # the listing matches no row of the file at all (crash, run 165)
            return False
        best = max(len(sig) for sig in fitting)
        return len(own) == best and all(sig == own for sig in fitting if len(sig) == best)

    def sole_product(self, vendor_title: Any, vendor_brand: Any) -> bool:
        """This row is the only product of its kind in the vendor file: no other row shares its line words.
        Then "the listing states a color / scent, the vendor row does not" cannot mean another version of it in
        this file, so that doubt alone need not hold the pair back (2026-11-30, BIOFREEZE: the file has ONE
        Cream Jar, and Amazon's "color: green" on it held 21 right listings in Review)."""
        key = _brand_key(vendor_brand)
        own = line_tokens(vendor_title, vendor_brand)
        return bool(own) and len(self.sig_products.get(key, {}).get(own, ())) == 1

    def title_trust_conflict(self, vendor_title: Any, vendor_brand: Any, amazon_title: Any) -> str | None:
        """Why a 90-from-the-title-alone approval should go to a person instead: "bundle" (the listing adds
        another product: "Cream + Overnight Cream"), or "other_row" (another row of the vendor file fits the
        listing's words as well or better: a Roll-On listing on the Gel Tube row).  None = no objection."""
        key = _brand_key(vendor_brand)
        vocab = self.vocab.get(key)
        if not vocab:
            return None
        if _looks_like_bundle(amazon_title, self.leaders.get(key, set())):
            return "bundle"
        own = line_tokens(vendor_title, vendor_brand)
        listing = _unglue(line_tokens(amazon_title, vendor_brand), vocab) & vocab
        if not own or not listing:
            return None
        own_fit = len(own & listing) if own <= listing else -1
        for sig in self.signatures[key]:
            if sig != own and sig <= listing and len(sig) >= max(own_fit, 1):
                return "other_row"
        return None

    def part_number_unique(self, part: Any) -> bool:
        """This part number belongs to exactly ONE row of the vendor file, so it names one exact variant
        (Morakniv: one item number per color).  False when several rows share it (Injinji: one style number for
        every size) or when the file is not known."""
        key = _part_key(part)
        return bool(key) and self.part_counts.get(key, 0) == 1

    def conflict(self, vendor_title: Any, vendor_brand: Any, amazon_title: Any) -> str | None:
        """A short plain sentence when the listing may be a different product line, else None (strong or weak)."""
        return self.assess(vendor_title, vendor_brand, amazon_title)[0]


_INDEX: dict[Any, tuple[float, LineIndex]] = {}
_LOCK = threading.Lock()


def register_line_index(key: Any, rows: Iterable[tuple[Any, Any]]) -> LineIndex:
    """Build and store an index for a run id (or 'eval').  rows = (brand, title) of the vendor rows."""
    index = LineIndex(rows)
    with _LOCK:
        _INDEX[key] = (time.time(), index)
    return index


def _load_run(run_id: int) -> LineIndex | None:
    try:
        from services import database
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT data_json FROM analytics_catalog_rows WHERE run_id=?", (int(run_id),)).fetchall()
        pairs = []
        for r in rows:
            try:
                d = json.loads(r["data_json"] or "{}")
            except (TypeError, ValueError):
                continue
            pairs.append((d.get("brand") or "", d.get("title") or "", d.get("itemid") or "", d.get("upc") or ""))
        return register_line_index(run_id, pairs) if pairs else None
    except Exception:  # noqa: BLE001 - without the vendor titles the check simply stays quiet
        return None


def index_for(key: Any) -> LineIndex | None:
    """The index for a run id (read from the run's catalog rows when needed) or for 'eval'."""
    if key is None:
        return None
    with _LOCK:
        hit = _INDEX.get(key)
    if hit and (key == "eval" or time.time() - hit[0] < CACHE_SECONDS):
        return hit[1]
    if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
        return _load_run(int(key)) or (hit[1] if hit else None)
    return hit[1] if hit else None


