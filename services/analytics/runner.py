"""
Background worker for Analytics runs.

Pipeline (per run):
  Tier 1 — UPC batch search       (SP-API searchCatalogItems, identifiers)
  Tier 2 — Item ID keyword search (SP-API searchCatalogItems, keywords)
  Tier 3 — Title keyword search   (SP-API searchCatalogItems, keywords + paging)

Each candidate ASIN is scored with the selected matcher against the source
row. If the same ASIN comes back from multiple tiers, we
dedupe and record which tiers contributed via the `sources` column.

Progress is reported by updating the run row in `analytics_runs` so the
UI's `loadAnalyticsRuns()` polling can show live phase / done / total.

This mirrors `AmazonAsinResearch1/app/services/amazon_client.py`'s
`batch_keyword_search` / `batch_identifier_search` flow, but skipped the
Celery / SQLAlchemy layer -- we run in a plain `threading.Thread` and
persist directly via `sqlite3`, matching the rest of catalog-verifier.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Any, Iterable

from services import database
from services.analytics.matching_core.adapter import build_pair, score_pair
from services.analytics import pack_multiplier
from services.analytics.matching_core.models import MatchResult, Verdict
from services.analytics.parser import SourceRow
from services.analytics.data_cleaning.normalize import normalize_text
from services.analytics.brand_extractor import enabled as brand_extractor_enabled, extract_brands
from services.spapi import get_catalog_api, sp_api_configured
from services.spapi.catalog import CatalogAPI

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Tunables — match AmazonAsinResearch1 defaults
# --------------------------------------------------------------------------- #

UPC_BATCH_SIZE = 20            # SP-API hard cap on identifiers per call
DEFAULT_TITLE_MAX_PAGES = 5    # what the wizard exposes (Analytics panel)
TITLE_PAGE_CAP = 10
PAGE_SLEEP = 0.6               # seconds between paged keyword calls (safety)


def _page_limit(max_pages):
    """Max pages for a keyword search. None => unlimited (walk Amazon's nextToken
    until it stops — no artificial cap); a positive N => at most N pages."""
    n = int(max_pages or 0)
    return None if n <= 0 else max(1, n)
AI_CLEAN_WORKERS = 3           # parallel GPT-4o-mini calls for title cleaning (Tier 1: 500 RPM)

AUTO_APPROVE = 90.0
REVIEW_FLOOR = 35.0


# --------------------------------------------------------------------------- #
# Run control — pause / stop flags
# --------------------------------------------------------------------------- #

# Maps run_id → "pause" | "stop"
_RUN_CONTROL: dict[int, str] = {}
_RUN_CONTROL_LOCK = threading.Lock()


def request_pause(run_id: int) -> None:
    with _RUN_CONTROL_LOCK:
        _RUN_CONTROL[run_id] = "pause"


def request_stop(run_id: int) -> None:
    with _RUN_CONTROL_LOCK:
        _RUN_CONTROL[run_id] = "stop"


def clear_control(run_id: int) -> None:
    with _RUN_CONTROL_LOCK:
        _RUN_CONTROL.pop(run_id, None)


def _check_control(run_id: int) -> str | None:
    """Return 'pause', 'stop', or None. Clears the flag if stop."""
    with _RUN_CONTROL_LOCK:
        return _RUN_CONTROL.get(run_id)


# --------------------------------------------------------------------------- #
# AI title cleaning — GPT-4o-mini
# --------------------------------------------------------------------------- #

_AI_CLEAN_SYSTEM = (
    "You are a product title cleaner. Given a vendor product title, return a "
    "clean, concise, search-friendly version suitable for an Amazon keyword "
    "search. Strip internal codes, excess punctuation, and all-caps formatting. "
    "Return only the cleaned title — nothing else."
)


def _clean_one_title(title: str) -> str:
    """Call GPT-4o-mini to clean a single vendor title. Returns original on error."""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return title
    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key)
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": _AI_CLEAN_SYSTEM},
                {"role": "user",   "content": title},
            ],
            max_tokens=60,
            temperature=0.0,
        )
        cleaned = (resp.choices[0].message.content or "").strip()
        return cleaned if cleaned else title
    except Exception as exc:
        log.warning("AI title clean failed for %r: %s", title[:60], exc)
        return title


def clean_titles_parallel(
    rows: list[SourceRow],
    run_id: int,
    workers: int = AI_CLEAN_WORKERS,
) -> dict[int, str]:
    """
    Return {row_idx: cleaned_title} for every row that has a title.
    Runs up to `workers` GPT-4o-mini calls in parallel.
    Stops early if a pause/stop is requested.
    """
    result: dict[int, str] = {}
    rows_with_titles = [(r.row_idx, r.title) for r in rows if r.title]
    total = len(rows_with_titles)
    done = 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_clean_one_title, title): (idx, title)
            for idx, title in rows_with_titles
        }
        for fut in as_completed(futures):
            idx, orig = futures[fut]
            try:
                result[idx] = fut.result()
            except Exception as exc:
                result[idx] = orig
                log.warning("AI title cleaning failed for run %s row %s: %s", run_id, idx, exc)
            done += 1
            if done % 50 == 0 or done == total:
                _update_progress(
                    run_id,
                    phase=f"Cleaning titles with AI ({done}/{total})",
                )
            if _check_control(run_id):
                pool.shutdown(wait=False, cancel_futures=True)
                break

    return result


# --------------------------------------------------------------------------- #
# Amazon item -> normalized dict the matcher understands
# --------------------------------------------------------------------------- #


def _first(items: list | None, key: str = "value") -> Any:
    """Pick `items[0][key]` defensively — SP-API items are dicts-of-lists."""
    if not items:
        return None
    first = items[0]
    if isinstance(first, dict):
        return first.get(key)
    return first


def _extract_sales_rank(raw: dict) -> tuple[int | None, str, list[dict]]:
    """
    Parse salesRanks from a raw SP-API item.

    Returns (main_rank, main_category, all_ranks) where:
      main_rank      — highest rank number across all entries (= broadest/top-level
                       category, matching the main BSR Amazon displays on the product
                       page). Subcategory ranks are always smaller numbers; the largest
                       number is the most general category rank.
      main_category  — category name for that main rank
      all_ranks      — list of {"rank": int, "category": str} for every entry
    """
    all_ranks: list[dict] = []
    main_rank: int | None = None
    main_category = ""

    for sr in (raw.get("salesRanks") or []):
        for group_key in ("classificationRanks", "displayGroupRanks"):
            for entry in (sr.get(group_key) or []):
                try:
                    r = int(entry.get("rank") or 0)
                except (TypeError, ValueError):
                    continue
                if r <= 0:
                    continue
                cat = str(entry.get("title") or "")
                all_ranks.append({"rank": r, "category": cat})
                if main_rank is None or r > main_rank:
                    main_rank = r
                    main_category = cat

    return main_rank, main_category, all_ranks


def _variation_info(raw: dict) -> tuple[str, str]:
    """(parent ASIN, variation theme) from the item's "relationships" data ('' when Amazon sent none):
    the listings that share a parent ASIN are Amazon's own variants of one product (sizes, colors ...)."""
    for group in raw.get("relationships") or []:
        for rel in (group or {}).get("relationships") or []:
            parents = (rel or {}).get("parentAsins") or []
            if parents:
                theme = (rel.get("variationTheme") or {}).get("theme") or ""
                return str(parents[0]).strip().upper(), str(theme)
    return "", ""


def normalize_amazon_item(raw: dict) -> dict:
    """
    Flatten a single SP-API Catalog Items v2022-04-01 item for the matcher adapter.
    """
    asin = raw.get("asin", "")

    summaries = raw.get("summaries") or []
    summary = summaries[0] if summaries else {}

    identifiers = raw.get("identifiers") or []
    upcs, eans, gtins = [], [], []
    for ident_group in identifiers:
        for ident in ident_group.get("identifiers", []):
            t = (ident.get("identifierType") or "").upper()
            v = (ident.get("identifier") or "").strip()
            if t == "UPC" and v:
                upcs.append(v)
            elif t == "EAN" and v:
                eans.append(v)
            elif t in ("GTIN", "GTIN14", "GTIN-14") and v:
                gtins.append(v)

    # Derive GTIN-14 from UPC-A or EAN-13 when SP-API doesn't return one directly.
    # GTIN-14 standard: UPC-A (12 digits) → "00" + UPC; EAN-13 (13 digits) → "0" + EAN.
    gtin_val = gtins[0] if gtins else ""
    if not gtin_val:
        if upcs and len(upcs[0]) == 12 and upcs[0].isdigit():
            gtin_val = "00" + upcs[0]
        elif eans and len(eans[0]) == 13 and eans[0].isdigit():
            gtin_val = "0" + eans[0]

    attrs = raw.get("attributes") or {}

    def _attr_str(key: str) -> str:
        v = _first(attrs.get(key))
        return str(v).strip() if v is not None else ""

    def _attr_type(key: str) -> str:
        """The 'type' label some attributes carry, e.g. unit_count -> 'Count'."""
        entries = attrs.get(key) or []
        first = entries[0] if entries else None
        if isinstance(first, dict):
            t = first.get("type")
            if isinstance(t, dict):
                return str(t.get("value") or "").strip()
            return str(t or "").strip()
        return ""

    # Pull bullet points + description from attributes (structure varies).
    bullets: list[str] = []
    for bp in (attrs.get("bullet_point") or []):
        if isinstance(bp, dict) and bp.get("value"):
            bullets.append(str(bp["value"]).strip())
    description = _attr_str("product_description")

    best_rank, best_rank_category, all_ranks = _extract_sales_rank(raw)
    parent_asin, variation_theme = _variation_info(raw)

    from services.analytics.vision_check import listing_image_urls

    return {
        "asin": asin,
        "title": summary.get("itemName") or _attr_str("item_name"),
        "brand": (
            summary.get("brand")
            or _attr_str("brand")
            or summary.get("manufacturer")
            or _attr_str("manufacturer")
        ),
        "manufacturer": summary.get("manufacturer") or _attr_str("manufacturer"),
        "mpn": summary.get("partNumber") or summary.get("modelNumber") or _attr_str("part_number"),
        "upc": upcs[0] if upcs else "",
        "ean": eans[0] if eans else "",
        "gtin": gtin_val,
        "parent_asin": parent_asin,           # Amazon's variation family ('' = none / not fetched)
        # Up to 3 listing photo links, MAIN first (2026-12-02): row thumbnails + the AI image check.
        # Empty for records fetched before this change — a new search fills them.
        "images": listing_image_urls(raw),
        "variation_theme": variation_theme,   # e.g. "SIZE/COLOR"
        "description": description,
        "bullet_points": bullets,
        "item_package_quantity": _attr_str("item_package_quantity"),
        "number_of_items": _attr_str("number_of_items"),
        "pack_count": _attr_str("pack_count"),          # 2026-11-24: read by pack_multiplier
        "attributes": {
            "color": _attr_str("color"),
            "size": _attr_str("size"),
            "material": _attr_str("material"),
        },
        "sales_rank": best_rank,
        "sales_rank_category": best_rank_category,
        "sales_ranks": all_ranks,
        # ---- NEW keys (for the shared attribute reader; nothing else reads them yet) ----
        "unit_count": _attr_str("unit_count"),
        "unit_count_type": _attr_type("unit_count"),
        "style": _attr_str("style") or str(summary.get("styleName") or "").strip(),
        "item_form": _attr_str("item_form"),
        "flavor": _attr_str("flavor"),
        "scent": _attr_str("scent"),
        "model_name": _attr_str("model_name"),
        "summary_color": str(summary.get("colorName") or "").strip(),
        "summary_size": str(summary.get("sizeName") or "").strip(),
        "upcs": upcs,
        "eans": eans,
        "gtins": gtins,
        # Preserve the original for later UI drill-down.
        "_raw": raw,
    }


# --------------------------------------------------------------------------- #
# DB helpers (thin wrappers over services.database._connect)
# --------------------------------------------------------------------------- #


def _with_conn():
    return database._connect()


def _create_run(
    name: str,
    marketplace: str,
    search_methods: list[str],
    pages_per_title: int,
    ai_clean_titles: bool,
    total_catalog_items: int,
    max_rank: int = 0,
    min_rank: int = 0,
    mode: str = "cpg",
    brand_col: str = "",
    brand_mode: str = "col",
    passthrough_cols: str = "",
    scoring_method: str = "weighted",
    use_query_agent: bool = False,
    use_llm_verifier: bool = False,
) -> int:
    with database._LOCK, _with_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO analytics_runs
              (name, marketplace, search_methods, pages_per_title,
               ai_clean_titles, total_catalog_items, max_rank, min_rank,
               vetting_mode, brand_col, brand_mode, passthrough_cols,
               scoring_method, use_query_agent, use_llm_verifier,
               status, progress_phase, progress_done, progress_total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', 'Queued', 0, ?)
            """,
            (
                name, marketplace, json.dumps(search_methods),
                int(pages_per_title), 1 if ai_clean_titles else 0,
                int(total_catalog_items), int(max_rank), int(min_rank),
                mode or "cpg", brand_col or "", brand_mode or "col",
                passthrough_cols or "",
                scoring_method,
                1 if use_query_agent else 0,
                1 if use_llm_verifier else 0,
                int(total_catalog_items),
            ),
        )
        return cur.lastrowid


def _save_catalog_rows(run_id: int, rows: Iterable[SourceRow]) -> None:
    with database._LOCK, _with_conn() as conn:
        conn.execute(
            "DELETE FROM analytics_catalog_rows WHERE run_id=?", (run_id,),
        )
        conn.executemany(
            "INSERT INTO analytics_catalog_rows(run_id, row_idx, data_json) "
            "VALUES (?, ?, ?)",
            [(run_id, r.row_idx, json.dumps(r.as_dict(), default=str))
             for r in rows],
        )


def _update_progress(
    run_id: int,
    phase: str | None = None,
    done: int | None = None,
    total: int | None = None,
    status: str | None = None,
) -> None:
    fields: list[str] = []
    params: list[Any] = []
    if phase is not None:
        fields.append("progress_phase=?"); params.append(phase)
    if done is not None:
        fields.append("progress_done=?");  params.append(int(done))
    if total is not None:
        fields.append("progress_total=?"); params.append(int(total))
    if status is not None:
        fields.append("status=?");         params.append(status)
    if not fields:
        return
    fields.append("updated_at=CURRENT_TIMESTAMP")
    params.append(run_id)
    with database._LOCK, _with_conn() as conn:
        conn.execute(
            f"UPDATE analytics_runs SET {', '.join(fields)} WHERE id=?",
            params,
        )

def _notify_teams_complete(run_id: int) -> None:
    """Best-effort Teams ping when an Offer Analysis run finishes -- per user
    request 2026-10-23 ("Teams notification on Offer/Vendor/Brand Analytics
    completion"). Never lets a notification failure affect the run itself."""
    from services import teams_notify
    if not teams_notify.is_configured():
        return
    try:
        with _with_conn() as conn:
            row = conn.execute(
                "SELECT name, verified_count, review_count, not_approved_count, "
                "total_candidates_found FROM analytics_runs WHERE id=?", (run_id,)
            ).fetchone()
        if not row:
            return
        name, verified, review, not_approved, total = row
        teams_notify.send_teams_message(
            f"✅ Offer Analysis run \"{name}\" is complete — "
            f"{total} candidates found ({verified} verified, {review} review, "
            f"{not_approved} not approved)."
        )
    except Exception:  # noqa: BLE001
        log.exception("[runner] Teams notification failed for run %s", run_id)


def _amz_pack_column(scores: dict) -> int | None:
    """The amz_pack column: vendor units per Amazon sale, computed by the scorer (adapter._add_pack); None = 1."""
    m = (scores.get("pack") or {}).get("multiplier")
    return m if m and m > 1 else None


def _upsert_candidate(
    run_id: int,
    row_idx: int,
    normalized: dict,
    source: dict,
    sources: list[str],
    max_rank: int = 0,
    min_rank: int = 0,
    extracted: dict | None = None,
    mode: str = "cpg",
    scoring_method: str = "weighted",
) -> str:
    """
    Score the candidate, write/merge it into analytics_candidates, and
    return the verdict string. If the ASIN already exists for this row
    from a prior tier, we keep the higher confidence and union the
    `sources` list.

    max_rank/min_rank filter ASINs outside the configured sales-rank window.
    Unknown/null rank is never penalised by either cap.
    extracted: brand fields from GPT-4o-mini extraction — used for more precise scoring.
    """
    asin = (normalized.get("asin") or "").strip().upper()
    if not asin:
        return "skip"

    # Save all fetched ASIN data to the global cache (strips _raw to save space).
    cache_data = dict(normalized)
    cache_data.pop("matching_title", None)
    database.save_asin_to_cache(asin, cache_data)

    scores, verdict = score_pair(
        source, normalized, method=scoring_method, mode=mode,
        extracted=extracted, sources=sources,
    )
    scores["scorer_verdict"] = verdict
    verdict = _cap_broad_only(verdict, scores, sources)
    conf = scores["confidence_score"]

    # amz_pack = vendor units per Amazon sale (services/analytics/pack_multiplier.py, 2026-11-24):
    # eaches on both sides, titles + vendor unit columns + Amazon fields + barcodes, and a person's
    # confirmed number always wins. scores["pack"] keeps the status (sure / probably / not_sure /
    # confirmed) and both numbers for the run page. None in the column = 1.
    amz_pack = _amz_pack_column(scores)

    sales_rank = normalized.get("sales_rank")  # int or None

    # Apply rank window: ASINs outside [min_rank, max_rank] are excluded
    # entirely from storage so they never appear in any tab.
    # max_rank: null/unknown rank passes through (new listings may not have BSR yet).
    # min_rank: null/unknown rank is ALSO excluded — setting a floor means the user
    #           only wants confirmed-ranked products (e.g. min_rank=1 = no unranked).
    _rank_val = int(sales_rank) if sales_rank is not None else None
    _bsr_excluded = (
        (max_rank > 0 and _rank_val is not None and _rank_val > max_rank) or
        (min_rank > 0 and (_rank_val is None or _rank_val < min_rank))
    )
    if _bsr_excluded:
        # Clean up any pre-existing row (e.g. from a prior tier that found the
        # ASIN before BSR was populated) so it stays invisible.
        with database._LOCK, _with_conn() as conn:
            conn.execute(
                "DELETE FROM analytics_candidates "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (run_id, row_idx, asin),
            )
        return "bsr_filtered"

    data_json = json.dumps({
        "asin": asin,
        "scores": scores,
        "amazon": normalized,
        "verdict": verdict,
    }, default=str)

    with database._LOCK, _with_conn() as conn:
        existing = conn.execute(
            "SELECT sources, confidence, verdict, data_json FROM analytics_candidates "
            "WHERE run_id=? AND row_idx=? AND asin=?",
            (run_id, row_idx, asin),
        ).fetchone()

        if existing is None:
            conn.execute(
                "INSERT INTO analytics_candidates"
                "(run_id, row_idx, asin, sources, confidence, verdict, amz_pack, sales_rank, data_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, row_idx, asin, json.dumps(sources),
                 conf, verdict, amz_pack, sales_rank, data_json),
            )
        else:
            try:
                prev_sources = json.loads(existing["sources"] or "[]")
            except (TypeError, ValueError):
                prev_sources = []
            merged = list(dict.fromkeys([*prev_sources, *sources]))  # dedupe, keep order
            if verdict == "review" and scores.get("broad_search_only") and set(merged) != {BROAD_TITLE_SOURCE}:
                verdict = scores.get("scorer_verdict") or verdict     # also found by a real search: no cap
                scores.pop("broad_search_only", None)
            previous_confidence = float(existing["confidence"] or 0)
            try:
                previous_data = json.loads(existing["data_json"] or "{}")
            except (TypeError, ValueError):
                previous_data = {}
            previous_scores = previous_data.get("scores") or {}
            previous_method = previous_scores.get("scoring_method")
            same_scorer = previous_method == scoring_method
            new_conf = max(conf, previous_confidence) if same_scorer else conf
            kept_previous = same_scorer and previous_confidence > conf
            if kept_previous:
                scores = previous_scores
                verdict = scores.get("scorer_verdict") or verdict
                scores.pop("category_mismatch", None)
                scores.pop("media_format_mismatch", None)
                normalized = previous_data.get("amazon") or normalized
            verdict = _cap_broad_only(verdict, scores, merged)
            data_json = json.dumps({
                "asin": asin,
                "scores": scores,
                "amazon": normalized,
                "verdict": verdict,
            }, default=str)
            conn.execute(
                "UPDATE analytics_candidates SET sources=?, confidence=?, "
                "  verdict=?, amz_pack=?, sales_rank=?, data_json=? "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (json.dumps(merged), new_conf, verdict, amz_pack, sales_rank, data_json,
                 run_id, row_idx, asin),
            )

    return verdict


def _save_extracted_brands(run_id: int, extracted: dict[int, dict]) -> None:
    """Merge extracted fields into analytics_catalog_rows.extracted_json."""
    if not extracted:
        return
    with database._LOCK, _with_conn() as conn:
        for row_idx, new_fields in extracted.items():
            row = conn.execute(
                "SELECT extracted_json FROM analytics_catalog_rows "
                "WHERE run_id=? AND row_idx=?",
                (run_id, row_idx),
            ).fetchone()
            try:
                existing = json.loads(row["extracted_json"] or "{}") if row else {}
            except (TypeError, ValueError):
                existing = {}
            existing.update(new_fields)
            conn.execute(
                "UPDATE analytics_catalog_rows SET extracted_json=? "
                "WHERE run_id=? AND row_idx=?",
                (json.dumps(existing, ensure_ascii=False), run_id, row_idx),
            )


def _normalize_source_rows(
    rows: list[SourceRow],
) -> tuple[list[SourceRow], dict[int, dict[str, Any]]]:
    """Apply the matcher's title normalization before retrieval and scoring."""
    normalized_rows: list[SourceRow] = []
    extracted: dict[int, dict[str, Any]] = {}
    for row in rows:
        normalized_title = normalize_text(row.title)
        normalized_search_title = normalize_text(row.search_term)
        extracted[row.row_idx] = {
            "normalized_title": normalized_title,
            "normalized_search_title": normalized_search_title,
        }
        normalized_rows.append(replace(
            row,
            title=normalized_title,
            search_title=normalized_search_title,
        ))
    return normalized_rows, extracted


def _load_extracted_brands(run_id: int) -> dict[int, dict]:
    """Load extracted brand fields from DB for an existing run."""
    with _with_conn() as conn:
        rows = conn.execute(
            "SELECT row_idx, extracted_json FROM analytics_catalog_rows "
            "WHERE run_id=? AND extracted_json IS NOT NULL",
            (run_id,),
        ).fetchall()
    result: dict[int, dict] = {}
    for r in rows:
        try:
            result[r["row_idx"]] = json.loads(r["extracted_json"] or "{}")
        except Exception:
            pass
    return result


def _save_query_agent_result(run_id: int, row_idx: int, result: dict[str, Any]) -> None:
    with database._LOCK, _with_conn() as conn:
        conn.execute(
            "UPDATE analytics_catalog_rows SET query_agent_json=? "
            "WHERE run_id=? AND row_idx=?",
            (json.dumps(result, ensure_ascii=False), run_id, row_idx),
        )


def _audit_run_approvals(
    run_id: int,
    scoring_method: str,
    mode: str,
    stop_event: "threading.Event | None" = None,
    progress_cb: Any = None,
) -> int:
    """Audit final scorer approvals and downgrade only explicitly flagged pairs.
    Returns the number of approvals audited.  stop_event (post-run button): stop after the current pair.
    progress_cb(done, total): called per pair so the run page can show a bar."""
    from services.analytics.matching_core.agents.verification_agent import (
        apply_audit,
        create_approval_auditor,
    )

    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT c.row_idx, c.asin, c.confidence, c.verdict, c.sources, "
            "c.review_status, c.data_json, r.data_json AS source_json, "
            "r.extracted_json, r.query_agent_json "
            "FROM analytics_candidates c "
            "JOIN analytics_catalog_rows r "
            "ON r.run_id=c.run_id AND r.row_idx=c.row_idx "
            "WHERE c.run_id=? AND c.verdict='verified' "
            "AND (c.review_status IS NULL OR c.review_status='') "
            "ORDER BY c.row_idx, c.asin",
            (run_id,),
        ).fetchall()

    pending: list[dict[str, Any]] = []
    for row in rows:
        try:
            candidate_data = json.loads(row["data_json"] or "{}")
            scores = candidate_data.get("scores") or {}
            if scores.get("scorer_verdict") != "verified":
                continue
            if scores.get("mpn_brand_match"):
                continue
            if (candidate_data.get("verification_audit") or {}).get("audited"):
                continue
            source = json.loads(row["source_json"] or "{}")
            extracted = json.loads(row["extracted_json"] or "{}")
            query_trace = json.loads(row["query_agent_json"] or "{}")
            sources = json.loads(row["sources"] or "[]")
        except (TypeError, ValueError):
            log.exception(
                "Could not load verification input for run %s row %s ASIN %s",
                run_id, row["row_idx"], row["asin"],
            )
            continue

        if query_trace.get("comparison_title"):
            source["title"] = query_trace["comparison_title"]
        else:
            source["title"] = extracted.get("normalized_title") or source.get("title", "")
        offer, candidate = build_pair(
            source,
            candidate_data.get("amazon") or {},
            extracted=extracted,
            sources=sources,
        )
        pending.append({
            "row_idx": row["row_idx"],
            "asin": row["asin"],
            "confidence": float(row["confidence"] or 0),
            "data": candidate_data,
            "offer": offer,
            "candidate": candidate,
            "result": MatchResult(
                offer_id=offer.offer_id,
                asin=candidate.asin,
                confidence=float(scores["confidence_score"]),
                verdict=Verdict.VERIFIED,
                signals=scores.get("signals") or {},
                reasons=scores.get("reasons") or [],
            ),
        })

    if not pending:
        return 0
    auditor = create_approval_auditor(run_id)       # the cost ledger ties its calls to this run
    audited = 0
    if progress_cb:
        progress_cb(0, len(pending))
    # Now started from the run page (after the run): the AI call happens OUTSIDE the DB lock and each pair is
    # written on its own, so the page can keep polling and shows verdicts change while the audit works.
    for item in pending:
        if stop_event is not None and stop_event.is_set():
            break
        audit_result = auditor.audit(
            item["offer"], item["candidate"], item["result"],
        )
        if audit_result.error:
            log.warning("LLM verifier failed for run %s ASIN %s: %s", run_id, item["asin"], audit_result.error)
            hit = _ai_error_kind(audit_result.error)
            if hit and hit[0] in _AI_STOP_KINDS:
                log.warning("LLM verifier stopped for run %s: %s %s", run_id, hit[1], hit[0])
                break                                  # every further call would fail the same way
        audit = audit_result.as_record()
        adjusted = apply_audit(item["result"], audit_result)
        data = item["data"]
        data["verification_audit"] = audit
        verdict = adjusted.verdict.value
        confidence = adjusted.confidence
        if adjusted.used_agent:
            data["scores"]["llm_verifier_flagged"] = True
        data["scores"]["reasons"] = adjusted.reasons
        data["scores"]["confidence_score"] = confidence
        data["scores"]["verdict"] = verdict
        with database._LOCK, _with_conn() as conn:
            conn.execute(
                "UPDATE analytics_candidates SET confidence=?, verdict=?, data_json=? "
                "WHERE run_id=? AND row_idx=? AND asin=? "
                "AND (review_status IS NULL OR review_status='')",
                (
                    confidence, verdict, json.dumps(data, default=str),
                    run_id, item["row_idx"], item["asin"],
                ),
            )
        audited += 1
        if progress_cb:
            progress_cb(audited, len(pending))
        if audited % 10 == 0:
            _recompute_run_counts(run_id)
    _recompute_run_counts(run_id)
    return audited

def _log_run_timing(run_id: int, pages_cap: int, timings: dict) -> None:
    """Remember how long each stage took, so /estimate can learn from real runs."""
    rows = [(run_id, tier, int(units), float(sec), int(pages_cap or 0))
            for tier, (sec, units) in timings.items() if units and units > 0 and sec > 0]
    if not rows:
        return
    try:
        with database._LOCK, _with_conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS analytics_run_timing ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER,"
                " tier TEXT, units INTEGER, seconds REAL, pages_cap INTEGER,"
                " created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            conn.executemany(
                "INSERT INTO analytics_run_timing(run_id, tier, units, seconds, pages_cap) "
                "VALUES (?,?,?,?,?)", rows,
            )
    except Exception:
        log.exception("Could not log run timing")

def _recompute_run_counts(run_id: int) -> None:
    with database._LOCK, _with_conn() as conn:
        rows = conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM analytics_candidates "
            "WHERE run_id=? GROUP BY verdict",
            (run_id,),
        ).fetchall()
        verified = review = not_approved = total = 0
        for r in rows:
            v = (r["verdict"] or "").lower()
            n = int(r["n"])
            total += n
            if v == "verified":       verified += n
            elif v == "review":       review += n
            elif v == "not_approved": not_approved += n
        conn.execute(
            "UPDATE analytics_runs SET total_candidates_found=?, "
            "  verified_count=?, review_count=?, not_approved_count=?, "
            "  updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (total, verified, review, not_approved, run_id),
        )


# --------------------------------------------------------------------------- #
# SP-API helpers — Tier 1/2/3 searches
# --------------------------------------------------------------------------- #


def _chunks(seq: list, size: int) -> Iterable[list]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _normalize_upc(upc: str) -> str:
    """Zero-pad 11-digit UPCs to 12 digits. UPC-A is always 12 digits;
    vendor exports commonly strip the leading zero."""
    if len(upc) == 11 and upc.isdigit():
        return "0" + upc
    return upc


def _ean13_check_digit(d12: str) -> str:
    """
    Compute the EAN-13 check digit for the first 12 digits.
    Odd positions (0-indexed even) ×1, even positions (0-indexed odd) ×3.
    """
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(d12))
    return str((10 - (total % 10)) % 10)


def _is_valid_upca(v: str) -> bool:
    """True when the 12-digit string is a self-consistent UPC-A (check digit OK).
    A genuine UPC-A passes; an EAN-13 with its trailing check digit dropped
    (e.g. "030521026849") fails — which is how we tell the two apart."""
    if len(v) != 12 or not v.isdigit():
        return False
    s = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(v[:11]))
    return str((10 - (s % 10)) % 10) == v[11]


def _all_id_forms(v: str) -> list[str]:
    """
    Return every plausible barcode form of a single identifier string so the
    lookup can match regardless of whether SP-API returns UPC-12, EAN-13, or
    GTIN-14.

    Rules (all assuming the input is numeric):
      12-digit  →  also produce EAN-13 ("0" + v) and GTIN-14 ("00" + v);
                   ALSO produce EAN-13 by appending the computed check digit —
                   covers vendor catalogs that store an EAN-13 with its trailing
                   check digit dropped (e.g. "030521026849" is really EAN
                   "0305210268494" with the final "4" cut off).
      13-digit  →  also produce GTIN-14 ("0" + v); if starts with "0", also UPC-12 (v[1:]);
                   ALSO produce the 12-digit truncation (v[:12]) so it matches a
                   vendor value that dropped the check digit.
      14-digit  →  also produce EAN-13 (v[1:]) and, if starts with "00", UPC-12 (v[2:])
    """
    if not v or not v.isdigit():
        return [v] if v else []
    forms: list[str] = [v]
    n = len(v)
    if n == 12:
        forms.append("0" + v)                      # → EAN-13 (UPC-A prefixed with 0)
        forms.append("00" + v)                     # → GTIN-14
        if not _is_valid_upca(v):
            # Not a self-consistent UPC-A → almost certainly an EAN-13 whose
            # trailing check digit was dropped.  Recover the full EAN-13.
            forms.append(v + _ean13_check_digit(v))
    elif n == 13:
        forms.append("0" + v)   # → GTIN-14
        if v.startswith("0"):
            forms.append(v[1:])  # → UPC-12 (EAN-13 derived from UPC-A)
        forms.append(v[:12])     # → 12-digit truncation (vendor dropped the check digit)
    elif n == 14:
        forms.append(v[1:])      # → EAN-13
        if v.startswith("00"):
            forms.append(v[2:])  # → UPC-12
    # Dedupe while preserving order.
    return list(dict.fromkeys(forms))


def _tier1_upc(
    api: CatalogAPI,
    rows: list[SourceRow],
    run_id: int = 0,
) -> tuple[dict[int, list[dict]], dict[int, list[dict]]]:
    """
    Batch UPC/EAN search via SP-API.

    Returns ``(matched, kw_unverified)`` — two {row_idx: [normalized items]} maps:
      * matched       — barcode-confirmed hits (structured passes 1-3 + Pass-4
                        keyword hits whose barcode matches) → caller tags "UPC".
      * kw_unverified — Pass-4 keyword hits whose barcode does NOT match the
                        searched UPC (often the SAME product under a different
                        Amazon UPC/ASIN).  Caller tags "UPC-KW" so they are vetted
                        by title/brand/size WITHOUT UPC credit.

    Four-pass strategy:
      Pass 1 — search as UPC (id_type="UPC") for all 12-digit identifiers.
      Pass 2 — search the same 12-digit identifiers as EAN-13 (prepend "0").
               Amazon indexes many CPG products as EAN-13 even when the physical
               label shows a 12-digit UPC-A barcode.
      Pass 3 — search any 13-digit EANs from the vendor catalog directly as
               id_type="EAN".  Vendor exports sometimes supply the EAN-13 (not
               the UPC-A) in the UPC column — Pass 1 would search them as
               id_type="UPC" (wrong type) so they need their own EAN pass.
      Pass 4 — keyword search on EVERY UPC string (since 2026-12-08; it used to run only
               for zero-result UPCs, which hid same-barcode pack listings behind the
               one "featured" ASIN passes 1-3 returned).
               Two causes of misses: (a) old ASINs (pre-2010, B000/B001/B002
               prefix) whose UPC fields were never registered in SP-API's catalog,
               and (b) SP-API returning only the "featured" ASIN when multiple
               ASINs share the same UPC (size/pack variants).  A keyword search
               on the UPC string hits Amazon's full-text index which finds both.

    The lookup table (`id_to_rows`) is built with ALL barcode forms of each
    catalog identifier (12-digit, 13-digit, 14-digit) so that a match succeeds
    regardless of which form SP-API happens to return in its identifiers array.
    """
    # Build id_to_rows with ALL barcode forms → row index mapping.
    id_to_rows: dict[str, list[int]] = {}
    for r in rows:
        if not r.upc:
            continue
        norm = _normalize_upc(r.upc.strip())
        for form in _all_id_forms(norm):
            id_to_rows.setdefault(form, []).append(r.row_idx)

    out: dict[int, list[dict]] = {}
    # Pass-4 keyword hits whose barcode does NOT match the searched UPC — kept
    # separately so the caller can vet them by title/brand/size WITHOUT giving
    # them UPC credit (source "UPC-KW").
    kw_extra: dict[int, list[dict]] = {}
    if not id_to_rows:
        return out, kw_extra

    def _run_batches(id_list: list[str], id_type: str, phase_offset: int = 0) -> None:
        """Send batches and populate `out`."""
        batches = list(_chunks(id_list, UPC_BATCH_SIZE))
        for i, batch in enumerate(batches):
            if run_id and _check_control(run_id):
                break
            if run_id:
                _update_progress(run_id, done=phase_offset + i, total=phase_offset + len(batches))
            try:
                data = api.search_by_identifiers(batch, id_type=id_type)
            except PermissionError:
                raise  # 403 — SP-API auth/roles problem; abort with a clear error
            except Exception as exc:
                log.warning("%s batch failed (%s): %s", id_type, len(batch), exc)
                continue
            for raw_item in (data.get("items") or []):
                normalized = normalize_amazon_item(raw_item)
                # Collect all barcode forms this item carries across UPC, EAN, GTIN.
                item_ids: set[str] = set()
                for v in filter(None, [
                    normalized.get("upc"),
                    normalized.get("ean"),
                    normalized.get("gtin"),
                ]):
                    for form in _all_id_forms(v):
                        item_ids.add(form)
                for uid in item_ids & id_to_rows.keys():
                    for ri in id_to_rows[uid]:
                        out.setdefault(ri, []).append(normalized)
        # Fix off-by-one: loop ends at done=N-1; mark all batches complete.
        if run_id and batches:
            _update_progress(
                run_id,
                done=phase_offset + len(batches),
                total=phase_offset + len(batches),
            )

    # Deduplicate while preserving order (catalog may have same UPC on multiple rows).
    all_ids = list(dict.fromkeys(id_to_rows.keys()))
    upcs_12 = [u for u in all_ids if u.isdigit() and len(u) == 12]
    eans_13 = [u for u in all_ids if u.isdigit() and len(u) == 13]

    # Pass 1: search all 12-digit forms as UPC
    if upcs_12:
        _run_batches(upcs_12, "UPC", phase_offset=0)

    # Pass 2: search 12-digit forms as EAN-13 (prepend "0")
    if upcs_12:
        upc1_batches = (len(upcs_12) + UPC_BATCH_SIZE - 1) // UPC_BATCH_SIZE
        log.info("UPC pass 2 (EAN-13): searching %d UPCs as EAN", len(upcs_12))
        _run_batches(["0" + u for u in upcs_12], "EAN", phase_offset=upc1_batches)

    # Pass 3: search 13-digit EANs directly as EAN
    # These come from vendor catalogs that export EAN-13 in the UPC column.
    # Pass 1 would search them as id_type="UPC" (wrong) so they need their own pass.
    if eans_13:
        upc12_batches = (len(upcs_12) + UPC_BATCH_SIZE - 1) // UPC_BATCH_SIZE
        ean_dup_batches = upc12_batches  # Pass 2 already incremented offset
        log.info("UPC pass 3 (EAN-13 direct): searching %d EANs from catalog", len(eans_13))
        _run_batches(eans_13, "EAN", phase_offset=upc12_batches + ean_dup_batches)

    # Pass 4: keyword fallback for rows that got zero results from passes 1–3.
    # Two known causes of misses:
    #   (a) Old ASINs (B000–B002 era) whose UPC was never populated in SP-API's
    #       structured identifier fields — identifier search finds nothing.
    #   (b) SP-API returns only the "featured" ASIN when multiple ASINs share a
    #       UPC (pack/size variants) — sibling variants are silently dropped.
    # A keyword search on the raw UPC string uses Amazon's full-text index and
    # recovers both cases.  We search the original (pre-pad) form AND the
    # zero-padded 12-digit form so both `50000765089` and `050000765089` are tried.
    # EVERY UPC goes through the keyword pass (2026-12-08, Cencora): the identifier search
    # returns only the "featured" ASIN when many listings share one barcode, so a pass-1-3
    # "hit" used to silence pass 4 - and the 8-pack and 12-pack listings carrying the
    # vendor's OWN barcode stayed invisible. The keyword index returns them all.
    missed_rows = [r for r in rows if r.upc]
    if missed_rows:
        # Build a deduplicated list of (upc_string, row_idx) pairs to search.
        seen_upc: set[str] = set()
        kw_pairs: list[tuple[str, int]] = []
        for r in missed_rows:
            raw_upc = r.upc.strip()
            norm_upc = _normalize_upc(raw_upc)
            for u in dict.fromkeys([raw_upc, norm_upc]):   # original then padded
                if u and u not in seen_upc:
                    seen_upc.add(u)
                    kw_pairs.append((u, r.row_idx))

        log.info("UPC pass 4 (keyword sweep, all rows): searching %d UPC strings as keywords "
                 "for %d rows", len(kw_pairs), len(missed_rows))

        # Map each UPC string back to all rows that share it (same UPC on multiple rows).
        upc_to_rows: dict[str, list[int]] = {}
        for u, ri in kw_pairs:
            upc_to_rows.setdefault(u, []).append(ri)

        _kw_total = len(upc_to_rows)
        _kw_done = 0
        if run_id and _kw_total:
            _update_progress(
                run_id,
                phase=f"Tier 1 / UPC keyword fallback ({_kw_total} items)",
                done=0,
                total=_kw_total,
            )

        for upc_kw, row_idxs in upc_to_rows.items():
            if run_id and _check_control(run_id):
                break
            try:
                data = api.search_by_keywords(keywords=upc_kw, page_size=20)
            except PermissionError:
                raise  # 403 — SP-API auth/roles problem; abort with a clear error
            except Exception as exc:
                log.warning("UPC keyword fallback failed for %r: %s", upc_kw, exc)
                _kw_done += 1
                if run_id and (_kw_done % 10 == 0 or _kw_done == _kw_total):
                    _update_progress(run_id, done=_kw_done, total=_kw_total)
                continue
            for raw_item in (data.get("items") or []):
                normalized = normalize_amazon_item(raw_item)
                # Does the returned listing actually carry the searched UPC?
                item_ids: set[str] = set()
                for v in filter(None, [
                    normalized.get("upc"),
                    normalized.get("ean"),
                    normalized.get("gtin"),
                ]):
                    for form in _all_id_forms(v):
                        item_ids.add(form)
                upc_forms = set(_all_id_forms(_normalize_upc(upc_kw)))
                barcode_match = bool(item_ids & upc_forms) or bool(item_ids & {upc_kw})
                # Barcode match → confirmed UPC hit (caller tags "UPC", gets UPC credit).
                # No barcode match → the keyword surfaced a DIFFERENT-barcode listing
                # (often the same product under another Amazon UPC/ASIN).  Keep it for
                # title/brand/size vetting (caller tags "UPC-KW", NO UPC credit) instead
                # of discarding: the scorer + hard rejects decide if it fits the vendor
                # product — a real same-product listing surfaces as Review/Approved while
                # coincidental keyword noise falls to Not Approved.
                target = out if barcode_match else kw_extra
                for ri in row_idxs:
                    if normalized not in target.get(ri, []):
                        target.setdefault(ri, []).append(normalized)
            _kw_done += 1
            if run_id and (_kw_done % 10 == 0 or _kw_done == _kw_total):
                _update_progress(run_id, done=_kw_done, total=_kw_total)
            time.sleep(PAGE_SLEEP)

    return out, kw_extra


def _tier2_itemid(
    api: CatalogAPI,
    rows: list[SourceRow],
    run_id: int = 0,
    max_pages: int = 1,
) -> dict[int, list[dict]]:
    """Keyword search per unique Item ID. Restricts to the row's brand (SP-API
    brandNames filter) so a bare numeric part number stops returning other brands'
    products, and paginates per `max_pages` (0 = unlimited)."""
    # group rows by item id, remembering a brand to scope the search
    term_to: dict[str, dict] = {}
    for r in rows:
        if not r.itemid:
            continue
        e = term_to.setdefault(r.itemid, {"rows": [], "brand": ""})
        e["rows"].append(r.row_idx)
        if not e["brand"] and r.brand:
            e["brand"] = r.brand

    limit = _page_limit(max_pages)
    out: dict[int, list[dict]] = {}
    terms = list(term_to.items())
    total_terms = len(terms)
    for i, (term, e) in enumerate(terms):
        if run_id and _check_control(run_id):
            break
        if run_id:
            _update_progress(run_id, done=i + 1, total=total_terms)
        brand = e["brand"]
        collected: list[dict] = []
        page_token = None
        page = 0
        while True:
            try:
                data = api.search_by_keywords(
                    term, page_token=page_token, page_size=20, max_retries=3,
                    brand_names=[brand] if brand else None,
                )
            except PermissionError:
                raise  # 403 — SP-API auth/roles problem; abort with a clear error
            except Exception as exc:
                log.warning("ItemID search failed for %r: %s", term, exc)
                break
            collected.extend(normalize_amazon_item(it) for it in (data.get("items") or []))
            page += 1
            page_token = (data.get("pagination") or {}).get("nextToken")
            if not page_token or (limit is not None and page >= limit):
                break
            time.sleep(PAGE_SLEEP)
        for ri in e["rows"]:
            out.setdefault(ri, []).extend(collected)
    return out


# Quantity / pack / size noise that breaks Amazon keyword search.  Strips
# slash-pack codes ("6/6.5oz", "24/1ct", "12/6pk/22.5oz", "pk/144"), standalone
# sizes ("6.5oz", "1000g"), and "pack of N" / "N count" / "N pk" etc.  Shade
# codes ("#46") and meaningful product numbers ("5 Hour", "WD40") are preserved.
_QTY_NOISE_RE = re.compile(
    r'\b\d+\s*/\s*\d*\.?\d*\s*(?:fl\s*)?(?:oz|ounces?|ml|milliliters?|liters?|l|g|grams?|kg|lbs?|gal|ct|count|pk|pack|ea|each)?'
    r'|\b(?:pk|pack|ct|count|cs|case|ea|dz|dozen)\s*/\s*\d+\b'
    r'|\b\d+(?:\.\d+)?\s*(?:fl\s*)?(?:oz|ounces?|ml|milliliters?|liters?|gallons?|gal|grams?|kg|lbs?|pounds?)\b'
    r'|\bpack\s+of\s+\d+\b|\bbox\s+of\s+\d+\b|\bset\s+of\s+\d+\b|\bcount\s+of\s+\d+\b'
    r'|\b\d+\s*[-\s]?(?:ct|count|pk|pack|pcs|pieces?|rolls?|pairs?|tubes?|vials?|sachets?)\b',
    re.IGNORECASE,
)


BROAD_TITLE_SOURCE = "Title (broad)"


def _cap_broad_only(verdict: str, scores: dict, sources: list[str]) -> str:
    """A listing found ONLY by the broad title query (brand + product type + size) is never auto-approved:
    its vague title passes the scorers without contradicting anything (Biofreeze test 2026-12-08: a Triple
    Target roll-on and a generic 4 oz spray got approved).  It goes to Review instead."""
    if verdict == "verified" and sources and all(s == BROAD_TITLE_SOURCE for s in sources):
        scores["broad_search_only"] = True
        return "review"
    return verdict


def _clean_search_query(text: str) -> str:
    """Strip pack/size noise from a vendor title so Amazon's keyword search
    matches on the real product words (e.g. 'VASELINE SPRAY 6/6.5oz ALOE' →
    'VASELINE SPRAY ALOE').  Keeps every meaningful product word."""
    c = _QTY_NOISE_RE.sub(" ", text or "")
    c = re.sub(r"\s*/\s*", " ", c)      # drop orphaned slashes left by pack codes
    return re.sub(r"\s+", " ", c).strip()


def _tier4_variations(
    api: CatalogAPI,
    candidates_by_row: dict[int, list[tuple[dict, str]]],
    run_id: int = 0,
    parents_per_row: int = 4,
    children_per_row: int = 20,
) -> dict[int, list[dict]]:
    """
    Tier 4 - the humans' trick, automated.  A product page carries a "Size: 1-pack |
    2-pack | 3-pack" box: Amazon's VARIATION family.  Search results hide most family
    members (each pack has its own barcode, and a no-offer listing leaves search
    entirely), but every fetched listing names its parent ASIN, and the parent names
    ALL its children.  So: take the parents of the candidates found so far, fetch each
    parent once, fetch the children we have not seen, and let them be scored like any
    candidate (the pack scoring understands their differing barcodes, 2026-12-08).
    """
    out: dict[int, list[dict]] = {}
    children_of: dict[str, list[str]] = {}       # parent asin -> child asins (shared across rows)
    fetched: dict[str, dict | None] = {}         # child asin -> normalized item (shared across rows)

    def _children(parent: str) -> list[str]:
        if parent in children_of:
            return children_of[parent]
        kids: list[str] = []
        try:
            raw = api.get_by_asin(parent, included_data="relationships,summaries")
            for group in raw.get("relationships") or []:
                for rel in (group or {}).get("relationships") or []:
                    kids.extend(str(a).strip().upper() for a in (rel.get("childAsins") or []))
        except Exception as exc:  # noqa: BLE001
            log.info("variation family: parent %s not fetchable (%s)", parent, exc)
        children_of[parent] = list(dict.fromkeys(kids))
        return children_of[parent]

    rows = list(candidates_by_row.items())
    for n, (ri, cands) in enumerate(rows):
        if run_id and _check_control(run_id):
            break
        if run_id:
            _update_progress(run_id, phase="Tier 4 / pack & size variants", done=n, total=len(rows))
        seen = {str(it.get("asin") or "").upper() for it, _src in cands}
        parents = list(dict.fromkeys(
            p for it, _src in cands
            for p in [str(it.get("parent_asin") or "").strip().upper()] if p
        ))[:parents_per_row]
        added = 0
        for parent in parents:
            for child in _children(parent):
                if added >= children_per_row:
                    break
                if not child or child in seen:
                    continue
                seen.add(child)
                if child not in fetched:
                    try:
                        fetched[child] = normalize_amazon_item(api.get_by_asin(
                            child,
                            included_data="summaries,identifiers,attributes,salesRanks,relationships,images"))
                    except Exception as exc:  # noqa: BLE001
                        log.info("variation family: child %s not fetchable (%s)", child, exc)
                        fetched[child] = None
                item = fetched[child]
                if item:
                    out.setdefault(ri, []).append(item)
                    added += 1
    return out


def _tier3_title(
    api: CatalogAPI,
    rows: list[SourceRow],
    max_pages: int,
    run_id: int = 0,
    extracted_brands: dict[int, dict] | None = None,
) -> dict[int, list[dict]]:
    """
    One paginated keyword search per unique title.

    Query = brand + cleaned vendor title.  The title is cleaned of pack/size
    noise ("6/6.5oz", "pk/144") which otherwise wrecks Amazon's keyword
    relevance, but every distinguishing product word is kept (so e.g. "aloe"
    survives — searching extracted brand+product_type alone would drop it and
    bury the right listing).  Extracted brand is preferred for the brand token;
    extracted product_type/model are appended as a fallback when the vendor
    has no usable title.
    """
    extracted_brands = extracted_brands or {}
    term_to_rows: dict[str, list[int]] = {}
    # Broader second query per row: brand + product type + size ("Biofreeze roll-on 3 oz").  The AI
    # keyword keeps descriptors like "Professional" / "Colorless" / "360" that many Amazon titles leave
    # out, so those listings never came back (Biofreeze test 2026-12-08: 2 of 3 missed listings).
    broad_to_rows: dict[str, list[int]] = {}
    for r in rows:
        ext = extracted_brands.get(r.row_idx) or {}
        brand = ext.get("brand") or r.brand or ""
        keyword = str(ext.get("search_keyword") or "").strip()
        cleaned = _clean_search_query(r.search_term)

        if keyword:
            term = keyword
            ptype = str(ext.get("product_type") or "").strip()
            if brand and ptype:
                specs = str(ext.get("keyword_specs") or "").strip()
                size = specs[len(keyword):].strip() if specs.lower().startswith(keyword.lower()) else ""
                broad = " ".join(p for p in (brand, ptype, size) if p)
                if broad.lower() != keyword.lower():
                    broad_to_rows.setdefault(broad, []).append(r.row_idx)
        elif cleaned:
            # brand + cleaned title (don't duplicate the brand if the title
            # already leads with it).
            if brand and brand.lower() not in cleaned.lower():
                term = f"{brand} {cleaned}".strip()
            else:
                term = cleaned
        elif brand and ext.get("product_type"):
            # No usable title — fall back to extracted fields.
            term = " ".join(
                p for p in [brand, ext.get("product_type"), ext.get("model")] if p
            )
        else:
            continue

        term_to_rows.setdefault(term, []).append(r.row_idx)

    out: dict[int, list[dict]] = {}
    terms = list(term_to_rows.items()) + [(t, ri) for t, ri in broad_to_rows.items() if t not in term_to_rows]
    total_terms = len(terms)
    for i, (term, row_idxs) in enumerate(terms):
        if run_id and _check_control(run_id):
            break
        if run_id and (i % 5 == 0 or i == total_terms - 1):
            _update_progress(run_id, done=i, total=total_terms)
        page_token = None
        collected: list[dict] = []
        # The broad query only needs page 1 (the listings it exists for sat at positions 5-6); more pages
        # just add vague listings to Review.
        limit = 1 if term not in term_to_rows else _page_limit(max_pages)
        page = 0
        while True:
            try:
                data = api.search_by_keywords(term, page_token=page_token, page_size=20)
            except PermissionError:
                raise  # 403 — SP-API auth/roles problem; abort with a clear error
            except Exception as exc:
                log.warning("Title search failed for %r: %s", term, exc)
                break
            items = data.get("items") or []
            collected.extend(normalize_amazon_item(it) for it in items)
            page += 1
            page_token = (data.get("pagination") or {}).get("nextToken")
            if not page_token or (limit is not None and page >= limit):
                break
            time.sleep(PAGE_SLEEP)
        is_broad = term not in term_to_rows
        for ri in row_idxs:
            out.setdefault(ri, []).extend({**it, "_broad_only": True} if is_broad else it for it in collected)
    for ri, items in out.items():              # a listing found by both queries counts once (main query wins)
        items.sort(key=lambda it: bool(it.get("_broad_only")))
        seen: set[str] = set()
        out[ri] = [it for it in items if not (it.get("asin") in seen or seen.add(it.get("asin")))]
    return out


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Re-score pipeline (background)
# --------------------------------------------------------------------------- #

_RESCORE_BATCH = 200  # candidates scored + written per DB transaction


def start_rescore(
    run_id: int, title_col: str, brand_col: str = "", max_rank: int = 0,
    min_rank: int = 0, brand_mode: str = "col",
) -> None:
    """Kick off a background re-score thread for an existing run.

    max_rank / min_rank: when >= 0, persist on the run row so future
    rescores default to these values.  Pass 0 to clear the cap.
    brand_mode: "text" means brand_col is a literal value applied to every row;
                "col" means brand_col is a column name looked up per row.
    """
    clear_control(run_id)
    # Persist rank caps and brand selection so future rescores pre-populate correctly.
    with database._LOCK, _with_conn() as conn:
        conn.execute(
            "UPDATE analytics_runs SET max_rank=?, min_rank=?, brand_col=?, brand_mode=? WHERE id=?",
            (int(max_rank), int(min_rank), brand_col or "", brand_mode or "col", run_id),
        )
    # Write "Rescoring" to the DB *before* launching the thread so that the
    # very first fetchAnalyticsRunDetail call (which happens right after the
    # endpoint returns) already sees an active status and starts polling.
    _update_progress(run_id, status="Rescoring",
                     phase="Re-scoring candidates…", done=0, total=0)
    thread = threading.Thread(
        target=_rescore_pipeline,
        args=(run_id, title_col, brand_col, max_rank, min_rank, brand_mode),
        daemon=True,
    )
    thread.start()


def _rescore_pipeline(
    run_id: int, title_col: str, brand_col: str = "", max_rank: int = 0,
    min_rank: int = 0, brand_mode: str = "col",
) -> None:
    """
    Re-score every candidate in `run_id` using `title_col` from each row's
    raw dict as the source title for the confidence scorer.
 
    Also updates analytics_catalog_rows.data_json so the Vendor Title column
    in the UI reflects the newly chosen title after rescoring.
 
    max_rank / min_rank: enforce rank window — candidates outside the range
    are forced to not_approved regardless of confidence.
    """
    try:
        # Sub-brands learned from this run's Amazon listings (brand_families.py), BEFORE the rescore, so the
        # brand + MPN rule already uses them below (also for runs made before this existed).
        try:
            from services.analytics.brand_families import ask_ai_about_brands, learn_sub_brands
            _update_progress(run_id, phase="Learning sub-brands from Amazon listings")
            learn_sub_brands(run_id)
            try:
                _update_progress(run_id, phase="AI brand check")
                with _ai_step(run_id, "AI brand check"):
                    ask_ai_about_brands(run_id)
            except Exception as exc:
                log.exception("AI brand check failed for run %s (rescore continues without it)", run_id)
                _note_step_crash(run_id, "AI brand check", exc)
        except Exception:
            log.exception("Sub-brand learning failed for run %s (rescore continues without it)", run_id)

        # CHANGED: the AI title reader (abbreviations + attributes) for rows where the rules are not enough.
        # Runs BEFORE the rows are loaded below, so this rescore already scores with what it found.
        try:
            from services.analytics.matching_core.agents.attr_ai import enrich_run
            if _run_uses_ai_reader(run_id):                 # the user's choice when the run was started
                _update_progress(run_id, phase="Reading vendor titles with AI where the rules are not enough")
                with _ai_step(run_id, "AI title reader"):
                    log.info("Run %s attribute AI (rescore): %s", run_id, enrich_run(run_id))
        except Exception as exc:
            log.exception("Attribute AI router failed for run %s (rescore continues without it)", run_id)
            _note_step_crash(run_id, "AI title reader", exc)
 
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            run_row = conn.execute(
                "SELECT vetting_mode, scoring_method FROM analytics_runs WHERE id=?", (run_id,)
            ).fetchone()
            rescore_mode = (run_row["vetting_mode"] if run_row else None) or "cpg"
            rescore_method = (run_row["scoring_method"] if run_row else None) or "weighted"
 
            cat_rows = conn.execute(
                "SELECT row_idx, data_json, query_agent_json FROM analytics_catalog_rows "
                "WHERE run_id=? ORDER BY row_idx",
                (run_id,),
            ).fetchall()
            cand_rows = conn.execute(
                "SELECT row_idx, asin, sources, data_json, review_status "
                "FROM analytics_candidates WHERE run_id=? ORDER BY row_idx",
                (run_id,),
            ).fetchall()
 
        # Load previously extracted brand fields (stored during the original run).
        extracted_brands_rescore = _load_extracted_brands(run_id)
        # Load pair-manager sets once for the whole rescore.
        # Build row_idx → catalog data map, also resolve new title per row.
        # Single pass — parse data_json once per row to build all three maps
        catalog_map: dict[int, dict] = {}
        title_by_row: dict[int, str] = {}
        brand_by_row: dict[int, str] = {}
        agent_title_by_row: dict[int, str] = {}      # NEW: expanded title from the query agent
        for r in cat_rows:
            try:
                d = json.loads(r["data_json"] or "{}")
            except (ValueError, TypeError):
                d = {}
            ri = int(r["row_idx"])
            catalog_map[ri] = d
            # NEW: the query agent's expanded title, kept apart from the vendor title
            try:
                _agent_title = str(
                    (json.loads(r["query_agent_json"] or "null") or {}).get("comparison_title") or ""
                ).strip()
            except (ValueError, TypeError, AttributeError):
                _agent_title = ""
            if _agent_title:
                agent_title_by_row[ri] = _agent_title
            raw = d.get("raw", {})
            if title_col and title_col in raw:
                title_by_row[ri] = str(raw.get(title_col) or "").strip()
            else:
                title_by_row[ri] = d.get("title", "")
            if brand_mode == "text" and brand_col:
                # Literal brand override — same value for every row.
                brand_by_row[ri] = brand_col
            elif brand_col and brand_col in raw:
                brand_by_row[ri] = str(raw.get(brand_col) or "").strip()
            else:
                brand_by_row[ri] = d.get("brand", "")
 
        total = len(cand_rows)
        _update_progress(run_id, done=0, total=total)
 
        cand_batch:   list[tuple] = []
        delete_batch: list[tuple] = []  # (run_id, row_idx, asin) — BSR-excluded rows
        cat_batch:    list[tuple] = []  # (new_data_json, run_id, row_idx)
        flushed_cat_rows: set[int] = set()
 
        def _flush(final_done: int) -> None:
            if delete_batch:
                with database._LOCK, _with_conn() as conn:
                    conn.executemany(
                        "DELETE FROM analytics_candidates "
                        "WHERE run_id=? AND row_idx=? AND asin=?",
                        delete_batch,
                    )
                delete_batch.clear()
            if cand_batch:
                with database._LOCK, _with_conn() as conn:
                    conn.executemany(
                        "UPDATE analytics_candidates "
                        "SET confidence=?, verdict=?, amz_pack=?, data_json=?, sales_rank=? "
                        "WHERE run_id=? AND row_idx=? AND asin=?",
                        cand_batch,
                    )
                cand_batch.clear()
            if cat_batch:
                with database._LOCK, _with_conn() as conn:
                    conn.executemany(
                        "UPDATE analytics_catalog_rows SET data_json=? "
                        "WHERE run_id=? AND row_idx=?",
                        cat_batch,
                    )
                cat_batch.clear()
            _update_progress(run_id, done=final_done, total=total)
 
        for i, c in enumerate(cand_rows):
            if _check_control(run_id):
                _flush(i)
                _update_progress(run_id, status="Stopped",
                                 phase="Stopped by user", done=i, total=total)
                return
 
            row_idx = int(c["row_idx"])
 
            # A manual or AI decision on this exact candidate (Approve/Discard,
            # Apply AI Decisions, Pair Manager, etc.) must survive a
            # rescore untouched -- confirmed live (2026-09-29, "Pedifix Sales
            # 52 Week" run) that rescore was silently overwriting confidence
            # AND verdict for every candidate with zero regard for
            # review_status, so 128 of that run's 210 "verified" candidates
            # had review_status='ai-rejected' (a real AI rejection) sitting
            # right back in the Approved bucket after the run's most recent
            # rescore. `get_run_detail`'s own promotion/demotion logic already
            # treats a non-empty review_status as sacrosanct in three separate
            # places -- rescore is the one path that never did.
            # ASIN Exclusivity was an automatic legacy rule, not a user
            # decision; let the selected scorer replace those old verdicts.
            review_status = (c["review_status"] or "").strip()
            # "ASIN claimed" / "Variant settled" / "Several variants approved" come from family_pass.py (automatic),
            # so those candidates are rescored too; the family pass below decides them again.
            if review_status and review_status not in ("ASIN Exclusivity", "ASIN claimed", "Variant settled",
                                                        "Several variants approved", "Best candidate, row unmatched"):
                continue
 
            cat = catalog_map.get(row_idx, {})
            new_title = title_by_row.get(row_idx, cat.get("title", ""))
 
            try:
                cand_data = json.loads(c["data_json"] or "{}")
            except (ValueError, TypeError):
                cand_data = {}
 
            amazon_data = cand_data.get("amazon", {})
            if not amazon_data:
                continue
 
            row_brand = brand_by_row.get(row_idx, cat.get("brand", ""))
            source = {
                "upc":          cat.get("upc", ""),
                "mpn":          cat.get("itemid", ""),
                "itemid":       cat.get("itemid", ""),
                "brand":        row_brand,
                "manufacturer": row_brand,
                "raw":          cat.get("raw") or {},   # NEW: the vendor file's own columns (COLOR, SIZE ...)
                "ai_unabbrev":  cat.get("ai_unabbrev"), # CHANGED: the unabbreviation agent's expanded title, if any
                "run_id": run_id,
            }
 
            try:
                sources_list = json.loads(c["sources"] or "[]")
            except (ValueError, TypeError):
                sources_list = []
 
            # NEW: score the same title the first pass scored: the agent's expanded title for rows
            # it handled, unless the user picked a title column. It is never written back over
            # the vendor title that is shown in the table.
            scoring_title = new_title if title_col else (agent_title_by_row.get(row_idx) or new_title)
            source["title"] = normalize_text(scoring_title)
            ext = {
                **(extracted_brands_rescore.get(row_idx) or {}),
            }
            # When the user explicitly set a text brand override, prevent the
            # AI-extracted brand from taking priority over it.
            if brand_mode == "text" and brand_col and ext.get("brand"):
                ext = {k: v for k, v in ext.items() if k != "brand"}
            scores, verdict = score_pair(
                source, amazon_data,
                method=rescore_method,
                extracted=ext or None,
                sources=sources_list,
                mode=rescore_mode,
            )
            scores["scorer_verdict"] = verdict
            verdict = _cap_broad_only(verdict, scores, sources_list)
            conf = scores["confidence_score"]
 
            # Re-extract sales_rank from the stored _raw SP-API payload when
            # the normalized dict is missing it (runs created before rank
            # extraction was added).  This backfills both the data_json and
            # the DB column so max_rank logic and the BSR display work correctly.
            cand_sales_rank = amazon_data.get("sales_rank")
            if cand_sales_rank is None:
                raw_sp = amazon_data.get("_raw") or {}
                if raw_sp:
                    cand_sales_rank, _, _ = _extract_sales_rank(raw_sp)
                    if cand_sales_rank is not None:
                        amazon_data["sales_rank"] = cand_sales_rank
                        cand_data["amazon"] = amazon_data
 
            # Apply rank window: items outside [min_rank, max_rank] are deleted.
            # min_rank also excludes null-ranked items (same logic as _upsert_candidate).
            _rscore_rank = int(cand_sales_rank) if cand_sales_rank is not None else None
            _rscore_bsr_excluded = (
                (max_rank > 0 and _rscore_rank is not None and _rscore_rank > max_rank) or
                (min_rank > 0 and (_rscore_rank is None or _rscore_rank < min_rank))
            )
            if _rscore_bsr_excluded:
                delete_batch.append((run_id, row_idx, str(c["asin"])))
                continue  # skip adding to cand_batch
 
            audit = cand_data.get("verification_audit") or {}
            if audit.get("flagged") and not scores.get("mpn_brand_match") and verdict != "not_approved":
                verdict = "review"
                conf = min(conf, 70.0)
                scores["llm_verifier_flagged"] = True
                reason = f"audit_flagged: {audit.get('reason') or 'LLM verifier flagged the match'}"
                reasons = scores.setdefault("reasons", [])
                if reason not in reasons:
                    reasons.append(reason)
 
            scores["verdict"] = verdict
            cand_data["scores"] = scores
            cand_data["verdict"] = verdict
            cand_data.pop("family_pass", None)       # CHANGED: fresh score; the family pass below decides again
 
            # Refresh amz_pack on rescore with the same pack step as a new run (confirmed numbers kept).
            new_amz_pack = _amz_pack_column(scores)
 
            cand_batch.append((
                float(conf), verdict, new_amz_pack, json.dumps(cand_data, default=str),
                cand_sales_rank,   # write back to the sales_rank DB column
                run_id, row_idx, str(c["asin"]),
            ))
 
            # Update the catalog row's title (and brand when overridden) once per unique row_idx.
            if row_idx not in flushed_cat_rows:
                updated_cat = dict(cat)
                updated_cat["title"] = new_title
                if brand_mode == "text" and brand_col:
                    updated_cat["brand"] = brand_col
                cat_batch.append((
                    json.dumps(updated_cat, default=str),
                    run_id, row_idx,
                ))
                flushed_cat_rows.add(row_idx)
 
            if len(cand_batch) >= _RESCORE_BATCH:
                _flush(i + 1)
 
        _flush(total)
 
        # CHANGED: the family pass (dedup + settle proven other variants) on the fresh scores
        try:
            from services.analytics.family_pass import run_family_pass
            run_family_pass(run_id)
        except Exception:
            log.exception("Family pass failed for run %d", run_id)
 
        # Recompute aggregate counts and restore "Complete" status.
        with database._LOCK, database._connect() as conn:
            conn.row_factory = sqlite3.Row
            verdict_rows = conn.execute(
                "SELECT verdict, COUNT(*) AS n FROM analytics_candidates "
                "WHERE run_id=? GROUP BY verdict",
                (run_id,),
            ).fetchall()
            verified = review = not_approved = total_c = 0
            for r in verdict_rows:
                v = (r["verdict"] or "").lower()
                n = int(r["n"])
                total_c += n
                if v == "verified":    verified += n
                elif v == "review":    review += n
                elif v == "not_approved": not_approved += n
            conn.execute(
                "UPDATE analytics_runs SET "
                "  total_candidates_found=?, verified_count=?, review_count=?, "
                "  not_approved_count=?, status='Complete', "
                "  progress_phase='Re-scoring complete', "
                "  progress_done=?, progress_total=?, "
                "  updated_at=CURRENT_TIMESTAMP "
                "WHERE id=?",
                (total_c, verified, review, not_approved, total, total, run_id),
            )
    except Exception:
        log.exception("Re-score pipeline failed for run %d", run_id)
        _update_progress(run_id, status="Error", phase="Re-score failed")
 

# --------------------------------------------------------------------------- #
# Main entrypoint
# --------------------------------------------------------------------------- #


def start_analytics_run(
    *,
    name: str,
    marketplace: str,
    search_methods: list[str],
    pages_per_title: int,
    ai_clean_titles: bool,
    source_rows: list[SourceRow],
    max_rank: int = 0,
    min_rank: int = 0,
    mode: str = "cpg",
    brand_col: str = "",
    brand_mode: str = "col",
    passthrough_cols: str = "",
    scoring_method: str = "weighted",
    use_query_agent: bool = False,
    use_llm_verifier: bool = False,
    use_ai_reader: bool = False,
    clean_amazon_titles: bool = False,
) -> int:
    """
    Create an analytics_runs row, persist source rows, and kick off a
    background thread that runs the 3-tier search + scoring. Returns
    the new run id so the caller can redirect/poll.

    max_rank / min_rank: exclude candidates outside the configured rank window.
    mode: "cpg" or "medical" — selects the matching scorer's mode.
    scoring_method: "weighted", "cascade", or "classifier".
    brand_col / brand_mode: saved for rescore pre-population.
    passthrough_cols: JSON array of vendor column header names to carry into export.
    """
    # 0 = unlimited (walk every page Amazon returns, no cap); positive N = cap at N.
    pages_per_title = max(0, int(pages_per_title or 0))
    run_id = _create_run(
        name=name, marketplace=marketplace, search_methods=search_methods,
        pages_per_title=pages_per_title, ai_clean_titles=ai_clean_titles,
        total_catalog_items=len(source_rows), max_rank=max_rank, min_rank=min_rank,
        mode=mode, brand_col=brand_col, brand_mode=brand_mode,
        passthrough_cols=passthrough_cols,
        scoring_method=scoring_method,
        use_query_agent=use_query_agent,
        use_llm_verifier=use_llm_verifier,
    )
    _save_catalog_rows(run_id, source_rows)
    # What do the vendor's barcodes name in the real world?  Warm the public-UPC-database cache in
    # the background (one lookup per new code, throttled); the run never waits for it - the UI reads
    # whatever is cached when a person opens a row (services/analytics/upc_lookup.py).
    try:
        from services.analytics.upc_lookup import warm_cache_async
        warm_cache_async((r.upc for r in source_rows), run_id=run_id)
    except Exception:  # noqa: BLE001 - enrichment must never stop a run
        log.exception("UPC-database cache warming could not start")
    with database._LOCK, database._connect() as conn:                # the AI title reader is a run option
        conn.execute("UPDATE analytics_runs SET use_ai_reader=? WHERE id=?", (int(bool(use_ai_reader)), run_id))
        conn.execute(
            "UPDATE analytics_runs SET clean_amazon_titles=? WHERE id=?",
            (int(bool(clean_amazon_titles)), run_id),
        )
        conn.commit()

    # Run in a daemon thread so uvicorn shuts down cleanly. This is
    # fine for the local-first catalog-verifier; a larger deployment
    # would swap this for a proper queue.
    thread = threading.Thread(
        target=_run_pipeline,
        args=(run_id, marketplace, search_methods, pages_per_title,
              ai_clean_titles, source_rows, False, max_rank, min_rank, mode,
              scoring_method, use_query_agent, use_llm_verifier, bool(use_ai_reader),
              bool(clean_amazon_titles)),
        daemon=True,
    )
    thread.start()
    return run_id


def resume_run(run_id: int) -> bool:
    """
    Resume a Paused run. Reloads the source rows from the DB and restarts
    the pipeline, skipping the search tiers that already finished.
    Returns False if the run isn't in a resumable state.
    """
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT * FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run or run["status"] not in ("Paused", "Stopped"):
            return False
        run_d = dict(run)
 
        cat_rows = conn.execute(
            "SELECT row_idx, data_json FROM analytics_catalog_rows "
            "WHERE run_id=? ORDER BY row_idx",
            (run_id,),
        ).fetchall()
 
    # Rebuild SourceRow list from persisted data_json.
    from services.analytics.parser import SourceRow
    source_rows: list[SourceRow] = []
    for r in cat_rows:
        try:
            d = json.loads(r["data_json"] or "{}")
        except (ValueError, TypeError):
            d = {}
        sr = SourceRow(
            row_idx=r["row_idx"],
            upc=d.get("upc") or "",
            upc_original=d.get("upc_original") or "",
            itemid=d.get("itemid") or "",
            title=d.get("title") or "",
            search_title=d.get("search_title") or "",
            brand=d.get("brand") or "",
            raw=d.get("raw") or {},          # CHANGED: keep the vendor file's own columns (COLOR, SIZE ...)
        )
        source_rows.append(sr)
 
    try:
        search_methods = json.loads(run_d.get("search_methods") or "[]")
    except (ValueError, TypeError):
        search_methods = []
 
    max_rank = int(run_d.get("max_rank") or 0)
    min_rank = int(run_d.get("min_rank") or 0)
    run_mode = run_d.get("vetting_mode") or "cpg"
    scoring_method = run_d.get("scoring_method") or "weighted"
    use_query_agent = bool(run_d.get("use_query_agent"))
    use_llm_verifier = bool(run_d.get("use_llm_verifier"))
    use_ai_reader = bool(run_d.get("use_ai_reader"))
    clean_amazon_titles = bool(run_d.get("clean_amazon_titles"))
 
    clear_control(run_id)
    _update_progress(run_id, status="Searching", phase="Resuming…")
 
    thread = threading.Thread(
        target=_run_pipeline,
        args=(run_id,
              run_d.get("marketplace") or "US",
              search_methods,
              int(run_d.get("pages_per_title") or 0),   # 0 = unlimited (see _page_limit)
              bool(run_d.get("ai_clean_titles")),
              source_rows,
              True,       # is_resume=True
              max_rank, min_rank, run_mode, scoring_method,
              use_query_agent, use_llm_verifier, use_ai_reader,
              clean_amazon_titles),
        daemon=True,
    )
    thread.start()
    return True
 

def _vet_and_store(
    run_id: int,
    rows_to_vet: list[SourceRow],
    candidates_by_row: dict[int, list[tuple[dict, str]]],
    extracted_brands: dict[int, dict],
    max_rank: int,
    min_rank: int,
    mode: str,
    phase_label: str,
    scoring_method: str = "cascade",
) -> None:
    """
    Score and persist every (row × ASIN) pair for ``rows_to_vet`` using the
    candidates accumulated so far in ``candidates_by_row``.
 
    Called after EACH search tier (not once at the very end) so candidates show
    up in the UI progressively and survive a pause/stop — they're written as
    soon as their tier completes instead of being held in memory for the whole
    run.  Safe to re-run for the same row: ``_upsert_candidate`` merges by
    (run_id, row_idx, asin), unioning the ``sources`` list and keeping the best
    confidence, so a later tier simply enriches the row's existing candidates.
    """
    total = len(rows_to_vet)
    if not total:
        return
    _update_progress(run_id, phase=phase_label, done=0, total=total)
    ai_titles = _load_ai_unabbrev(run_id)          # CHANGED: AI-expanded titles saved by the router step
    done = 0
    for r in rows_to_vet:
        source_dict = r.as_source_dict()
        source_dict.setdefault("raw", getattr(r, "raw", None) or {})
        source_dict["run_id"] = run_id
        if r.row_idx in ai_titles:                 # CHANGED: read as the soft source "ai_title"
            source_dict["ai_unabbrev"] = ai_titles[r.row_idx]
        ext = extracted_brands.get(r.row_idx)
        by_asin: dict[str, tuple[dict, list[str]]] = {}
        for item, source_label in candidates_by_row.get(r.row_idx, []):
            asin = (item.get("asin") or "").upper()
            if not asin:
                continue
            if asin in by_asin:
                by_asin[asin] = (by_asin[asin][0],
                                 list(dict.fromkeys(by_asin[asin][1] + [source_label])))
            else:
                by_asin[asin] = (item, [source_label])
 
        for asin, (item, srcs) in by_asin.items():
            _upsert_candidate(
                run_id, r.row_idx, item, source_dict, srcs,
                max_rank, min_rank, extracted=ext,
                mode=mode, scoring_method=scoring_method,
            )
        done += 1
        if done % 25 == 0 or done == total:
            _update_progress(run_id, done=done)
    _recompute_run_counts(run_id)
 

def _load_ai_unabbrev(run_id: int) -> dict[int, dict]:
    """NEW: {row_idx: data_json["ai_unabbrev"]} for the vendor rows the AI router expanded (attr_ai.enrich_run)."""
    out: dict[int, dict] = {}
    try:
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT row_idx, json_extract(data_json, '$.ai_unabbrev') AS ai FROM analytics_catalog_rows "
                "WHERE run_id=? AND json_extract(data_json, '$.ai_unabbrev') IS NOT NULL",
                (run_id,),
            ).fetchall()
        for r in rows:
            try:
                value = json.loads(r["ai"] or "null")
            except (TypeError, ValueError):
                value = None
            if isinstance(value, dict):
                out[int(r["row_idx"])] = value
    except Exception:  # noqa: BLE001 - without it the rows are simply scored without the AI-expanded title
        log.exception("Could not load AI-expanded titles for run %s", run_id)
    return out

# --------------------------------------------------------------------------- #
# Run bookkeeping: finished search tiers (for resume) and AI notices (for the UI)
# --------------------------------------------------------------------------- #

def _json_list(text: Any) -> list:
    try:
        value = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _get_tiers_done(run_id: int) -> set[str]:
    with database._connect() as conn:
        row = conn.execute("SELECT tiers_done FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    return set(_json_list(row[0] if row else None))


def _set_tiers_done(run_id: int, tiers: list[str]) -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute("UPDATE analytics_runs SET tiers_done=? WHERE id=?", (json.dumps(tiers), run_id))
        conn.commit()


def _mark_tier_done(run_id: int, tier: str) -> None:
    """A search tier finished for ALL rows; a resumed run skips it (and only it)."""
    done = _get_tiers_done(run_id)
    if tier not in done:
        _set_tiers_done(run_id, sorted(done | {tier}))


def _load_saved_candidates(run_id: int) -> dict[int, list[tuple[dict, str]]]:
    """The candidates a run already stored, in the shape the tiers build (normalized item, source), so a resumed
    run scores later tiers with everything found before the pause, and the query agent skips rows that have them."""
    out: dict[int, list[tuple[dict, str]]] = {}
    with database._connect() as conn:
        rows = conn.execute("SELECT row_idx, sources, data_json FROM analytics_candidates WHERE run_id=?",
                            (run_id,)).fetchall()
    for row_idx, sources, data_json in rows:
        try:
            item = (json.loads(data_json or "{}") or {}).get("amazon") or {}
        except (TypeError, ValueError):
            continue
        if not item.get("asin"):
            continue
        for src in _json_list(sources) or ["UPC"]:
            out.setdefault(row_idx, []).append((item, str(src)))
    return out


# Provider error texts -> (what happened, which provider).  Only texts the AI SDKs produce: an Amazon SP-API
# throttle (also a 429) never matches, so it can not show up as an AI notice.
_AI_ERROR_SIGNS = (
    ("credit balance is too low", "out of credits", "Anthropic (Claude)"),
    ("reached your specified api usage limits", "usage limit reached", "Anthropic (Claude)"),
    ("api usage limits", "usage limit reached", "Anthropic (Claude)"),
    ("billing_hard_limit_reached", "usage limit reached", "OpenAI (GPT)"),
    ("billing hard limit", "usage limit reached", "OpenAI (GPT)"),
    ("insufficient_quota", "out of credits", "OpenAI (GPT)"),
    ("exceeded your current quota", "out of credits", "OpenAI (GPT)"),
    ("rate_limit_error", "rate limit reached", "Anthropic (Claude)"),
    ("rate_limit_exceeded", "rate limit reached", "OpenAI (GPT)"),
    ("authentication_error", "API key invalid or missing", "Anthropic (Claude)"),
    ("invalid x-api-key", "API key invalid or missing", "Anthropic (Claude)"),
    ("invalid_api_key", "API key invalid or missing", "OpenAI (GPT)"),
    ("incorrect api key", "API key invalid or missing", "OpenAI (GPT)"),
    ("overloaded_error", "provider unavailable", "Anthropic (Claude)"),
)
_AI_STOP_KINDS = ("out of credits", "usage limit reached", "API key invalid or missing")   # retrying cannot help


def _ai_error_kind(text: Any) -> tuple[str, str] | None:
    """(kind, provider) for an AI provider error text, else None."""
    low = str(text or "").lower()
    for needle, kind, provider in _AI_ERROR_SIGNS:
        if needle in low:
            return kind, provider
    if "apiconnectionerror" in low or "apitimeouterror" in low:
        return "provider unavailable", ("Anthropic (Claude)" if "anthropic" in low else
                                        "OpenAI (GPT)" if "openai" in low else "AI provider")
    return None


class _AIErrorWatcher(logging.Handler):
    """Collects AI provider failures from the log while one AI step runs (every AI module logs its errors).
    The FIRST failure of each kind is shown on the run page at once (notice + progress line); the rest are
    counted and added when the step ends."""

    def __init__(self, run_id: int = 0, step: str = "") -> None:
        super().__init__(logging.WARNING)
        self.run_id, self.step = run_id, step
        self.found: dict[tuple[str, str], int] = {}
        self._busy = False                      # no recursion when saving the notice logs something itself

    def emit(self, record: logging.LogRecord) -> None:
        if self._busy:
            return
        try:
            text = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                text += f" {type(exc).__module__}.{type(exc).__name__} {exc}"
        except Exception:  # noqa: BLE001
            return
        hit = _ai_error_kind(text)
        if not hit:
            return
        first = hit not in self.found
        self.found[hit] = self.found.get(hit, 0) + 1
        if first and self.run_id:
            self._busy = True
            try:
                _add_ai_notice(self.run_id, self.step, hit[0], hit[1], 1, detail=text[:300])
                _update_progress(self.run_id, phase=f"{self.step}: {hit[1]} — {hit[0]}; continuing")
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._busy = False


def _add_ai_notice(run_id: int, step: str, kind: str, provider: str, count: int = 1, detail: str = "",
                   skipped: bool = False) -> None:
    """One line for the run page: '<step>: <provider> <kind>'.  The same step + kind is kept once (count added).
    detail = the provider's own error text (shown on hover); skipped = the step did not run at all."""
    with database._LOCK, database._connect() as conn:
        row = conn.execute("SELECT ai_notices FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
        notices = _json_list(row[0] if row else None)
        for n in notices:
            if n.get("step") == step and n.get("kind") == kind:
                n["count"] = int(n.get("count") or 0) + count
                n["skipped"] = bool(n.get("skipped")) or skipped
                n["detail"] = n.get("detail") or detail
                break
        else:
            notices.append({"step": step, "kind": kind, "provider": provider, "count": count,
                            "skipped": skipped, "detail": detail,
                            "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        conn.execute("UPDATE analytics_runs SET ai_notices=? WHERE id=?", (json.dumps(notices), run_id))
        conn.commit()


@contextmanager
def _ai_step(run_id: int, step: str):
    """Wrap one AI step: provider failures it logs (no credits, rate limit, bad key, outage) become a notice on
    the run page.  (While two runs work at the same time, a failure can show on both.)"""
    watcher = _AIErrorWatcher(run_id, step)
    root = logging.getLogger()
    root.addHandler(watcher)
    try:
        yield watcher
    finally:
        root.removeHandler(watcher)
        for (kind, provider), count in watcher.found.items():
            if count > 1:                                   # the first one was saved when it happened
                try:
                    _add_ai_notice(run_id, step, kind, provider, count - 1)
                except Exception:  # noqa: BLE001
                    log.exception("Could not save the AI notice for run %s", run_id)


def _note_step_crash(run_id: int, step: str, exc: BaseException) -> None:
    """An AI step stopped on an error that is NOT a provider problem (a bug, bad data ...): the run page says so
    too, with the error on hover, instead of staying silent.  A provider problem is already noted by _ai_step."""
    text = f"{type(exc).__module__}.{type(exc).__name__}: {exc}"
    if exc.__cause__ is not None:        # "cleanup failed for N batches" wraps the provider's own error:
        text += f" (cause: {type(exc.__cause__).__name__}: {exc.__cause__})"     # classify by the cause too
    if _ai_error_kind(text):
        return
    try:
        _add_ai_notice(run_id, step, "stopped on a program error", "this app", 1, detail=text[:300], skipped=True)
    except Exception:  # noqa: BLE001
        log.exception("Could not save the AI notice for run %s", run_id)


def _note_title_cleanup_failure(run_id: int, exc: BaseException) -> None:
    """Some title batches failed even after retries (the rest were kept): say how many, not 'skipped'."""
    failed = getattr(exc, "failed_titles", None)
    if failed is None:
        _note_step_crash(run_id, "Amazon title cleanup", exc)
        return
    try:
        _add_ai_notice(run_id, "Amazon title cleanup", "left some titles uncleaned", "this app", failed,
                       detail=str(exc)[:300], skipped=False)
    except Exception:  # noqa: BLE001
        log.exception("Could not save the AI notice for run %s", run_id)


def _ping_anthropic() -> str:
    """One tiny request to Claude (1 output token, no retries, short timeout) before a run's Claude steps start:
    '' when Claude answers, else the error text.  Costs a fraction of a cent; saves a run from sitting on calls
    that can only fail."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return "no ANTHROPIC_API_KEY in .env (invalid x-api-key)"
    try:
        from anthropic import Anthropic
        from services.analytics.matching_core.agents.query_agent import MODEL
        Anthropic(api_key=key, max_retries=0, timeout=20.0).messages.create(
            model=MODEL, max_tokens=1, messages=[{"role": "user", "content": "ping"}],
        )
        return ""
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__module__}.{type(exc).__name__}: {exc}"


def _run_uses_ai_reader(run_id: int) -> bool:
    with database._connect() as conn:
        row = conn.execute("SELECT use_ai_reader FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    return bool(row and row[0])


def _run_pipeline(
    run_id: int,
    marketplace: str,
    search_methods: list[str],
    pages_per_title: int,
    ai_clean_titles: bool,
    source_rows: list[SourceRow],
    is_resume: bool = False,
    max_rank: int = 0,
    min_rank: int = 0,
    mode: str = "cpg",
    scoring_method: str = "weighted",
    use_query_agent: bool = False,
    use_llm_verifier: bool = False,
    use_ai_reader: bool = False,
    clean_amazon_titles: bool = False,
) -> None:
    """Do the work. All errors are caught and recorded on the run row.
    is_resume: the run was paused / stopped before; search tiers that already finished are skipped (they are
    recorded in analytics_runs.tiers_done), the others run for every row, with the candidates found earlier."""
    try:
        if not sp_api_configured():
            _update_progress(
                run_id, status="Error",
                phase="SP-API credentials not configured. Add them to .env and restart.",
            )
            return
 
        # On resume: skip the search TIERS that already finished for every row (not the rows that have a
        # candidate: a row found by UPC still needs the title search if the run stopped before it).
        tiers_done: set[str] = _get_tiers_done(run_id) if is_resume else set()
        if not is_resume:
            _set_tiers_done(run_id, [])
        log.info("Run %s: %s, tiers already done: %s", run_id, "resume" if is_resume else "start",
                 sorted(tiers_done) or "none")

        # Claude steps the user ticked: check once that Claude answers at all.  If it cannot (no credits, usage
        # limit, bad key, not reachable) the run page says so at once and those steps are skipped for this run.
        # (the LLM query fallback and approval verifier are run-page actions now, not part of the search)
        claude_steps = [(name, role) for on, name, role in (
            (use_ai_reader, "AI title reader", "reader"),
            (clean_amazon_titles, "Amazon title cleanup", "cleanup")) if on]
        if claude_steps:
            _update_progress(run_id, status="Searching", phase="Checking the AI provider (Claude)…")
            problem = _ping_anthropic()
            if problem:
                kind, provider = _ai_error_kind(problem) or ("not reachable", "Anthropic (Claude)")
                passing = kind in ("rate limit reached", "provider unavailable")   # may work again in a minute
                # the title cleanup can run on OpenAI alone (2026-12-03), so a dead Claude does not skip it
                openai_ready = bool(os.getenv("OPENAI_API_KEY"))
                for step, role in claude_steps:
                    if role == "cleanup" and not passing and openai_ready:
                        continue                      # the cleaner reports "fell back to OpenAI" itself
                    if role == "reader" and not passing and openai_ready:
                        _add_ai_notice(run_id, step, "fell back to OpenAI", "Anthropic (Claude)", 1,
                                       detail=f"Claude did not answer ({problem[:200]}); the title reader "
                                              "runs on OpenAI for this run.")
                        continue
                    _add_ai_notice(run_id, step, kind, provider, 1, detail=problem[:300], skipped=not passing)
                log.warning("Run %s: Claude check failed (%s): %s", run_id, kind, problem[:300])
                if not passing:
                    use_query_agent = use_llm_verifier = False
                    if not openai_ready:
                        use_ai_reader = False
                    if openai_ready and (clean_amazon_titles or use_ai_reader):
                        _update_progress(run_id, phase=f"Claude: {kind} — the title steps will use OpenAI")
                    else:
                        clean_amazon_titles = False
                        _update_progress(run_id, phase=f"Claude: {kind} — continuing without the Claude steps")

        if ai_clean_titles and not brand_extractor_enabled():
            _add_ai_notice(
                run_id,
                "Vendor keyword generation",
                "missing_api_key",
                "Anthropic or OpenAI",
                detail="Set ANTHROPIC_API_KEY or OPENAI_API_KEY to generate vendor keywords.",
                skipped=True,
            )

        api = get_catalog_api(marketplace)
        total = len(source_rows)
        done = 0
        _update_progress(run_id, status="Searching", phase="Starting", done=0, total=total)
 
        # a resumed run starts from the candidates it already stored
        candidates_by_row: dict[int, list[tuple[dict, str]]] = _load_saved_candidates(run_id) if is_resume else {}
        attempted_amazon_titles = {
            (item.get("title") or "").strip()
            for items in candidates_by_row.values()
            for item, _ in items
            if item.get("matching_title")
        }

        def _clean_candidate_titles() -> None:
            if not clean_amazon_titles:
                return
            titles = list(dict.fromkeys(
                (item.get("title") or "").strip()
                for items in candidates_by_row.values()
                for item, _ in items
                if (item.get("title") or "").strip()
                and not item.get("matching_title")
                and (item.get("title") or "").strip() not in attempted_amazon_titles
            ))
            if not titles:
                return
            attempted_amazon_titles.update(titles)
            _update_progress(run_id, phase=f"Cleaning Amazon titles (0/{len(titles)})")
            try:
                from services.analytics.data_cleaning.amazon_title_cleaner import (
                    clean_amazon_titles as clean_titles,
                )

                def _clean_progress(done: int, total_titles: int) -> None:
                    _update_progress(
                        run_id,
                        phase=f"Cleaning Amazon titles ({done}/{total_titles})",
                    )

                fallback_notes: list = []
                with _ai_step(run_id, "Amazon title cleanup"):
                    cleaned = clean_titles(
                        titles,
                        progress_cb=_clean_progress,
                        run_id=run_id,
                        fallback_notes=fallback_notes,
                    )
                if fallback_notes:
                    fn = fallback_notes[0]
                    _add_ai_notice(run_id, "Amazon title cleanup", "fell back to OpenAI",
                                   "Anthropic (Claude)", count=int(fn.get("batches") or 1),
                                   detail=f"Claude did not answer ({fn.get('error') or 'no detail'}); "
                                          f"{fn.get('titles') or '?'} titles were cleaned with OpenAI instead. "
                                          "Results are unaffected - check why Claude is unreachable "
                                          "(.env key / provider status).")
                for items in candidates_by_row.values():
                    for item, _ in items:
                        title = (item.get("title") or "").strip()
                        if title in cleaned:
                            item["matching_title"] = cleaned[title]
            except Exception as exc:
                cleaned = getattr(exc, "partial", None) or {}   # PartialCleanup: keep the batches that worked
                log.exception(
                    "Amazon-title cleanup failed for run %s; %d title(s) cleaned, the rest keep the original",
                    run_id, len(cleaned),
                )
                _note_title_cleanup_failure(run_id, exc)
            for items in candidates_by_row.values():
                for item, _ in items:
                    title = (item.get("title") or "").strip()
                    if title in cleaned:
                        item["matching_title"] = cleaned[title]
 
        # ------------------------------------------------------------------ #
        # Helper: check for pause/stop after each major step
        # ------------------------------------------------------------------ #
        def _handle_control() -> bool:
            """Return True if pipeline should stop (pause or stop)."""
            ctrl = _check_control(run_id)
            if ctrl == "stop":
                _update_progress(run_id, status="Stopped", phase="Stopped by user")
                _recompute_run_counts(run_id)
                return True
            if ctrl == "pause":
                _update_progress(run_id, status="Paused", phase="Paused by user")
                _recompute_run_counts(run_id)
                return True
            return False
 
        _update_progress(run_id, phase="Normalizing vendor titles")
        original_source_rows = source_rows
        source_rows, extracted_brands = _normalize_source_rows(
            source_rows,
        )
        _save_extracted_brands(run_id, extracted_brands)
 
        # AI title reader (attr_ai, Claude): only when the user ticked it for this run
        if use_ai_reader:
            try:
                from services.analytics.matching_core.agents.attr_ai import enrich_run
                _update_progress(run_id, phase="Reading vendor titles with AI where the rules are not enough")
                with _ai_step(run_id, "AI title reader"):
                    _ai = enrich_run(run_id)
                log.info("Run %s attribute AI: %s", run_id, _ai)
            except Exception as exc:
                log.exception("Attribute AI router failed for run %s (run continues without it)", run_id)
                _note_step_crash(run_id, "AI title reader", exc)
        if _handle_control():
            return
 
        # --- Brand extraction (GPT-4o-mini, only when ai_clean_titles enabled) ---
        # Extracts brand / product_type / model / size / pack_info from vendor
        # titles. Used to build better Tier 3 search queries and improve scorer
        # brand matching.  Stored in DB so rescore can reuse without re-calling.
        ai_extracted: dict[int, dict] = {}
        if ai_clean_titles and brand_extractor_enabled():
            _update_progress(run_id, phase="Extracting product fields with AI…")
 
            def _extraction_progress(done: int, total_ext: int) -> None:
                _update_progress(
                    run_id,
                    phase=f"Extracting product fields ({done}/{total_ext})",
                    done=done,
                    total=total_ext,
                )
 
            with _ai_step(run_id, "AI reads vendor titles"):
                ai_extracted = extract_brands(
                    original_source_rows, run_id, progress_cb=_extraction_progress,
                    # the "old" scorer reproduces the old pipeline: the reader runs pure OpenAI
                    provider="openai" if scoring_method == "old" else None,
                )
                for row_idx, fields in ai_extracted.items():
                    extracted_brands.setdefault(row_idx, {}).update(fields)
            _save_extracted_brands(run_id, extracted_brands)
            from services.analytics.brand_extractor import last_fallback as _kw_fallback
            if _kw_fallback.get("fallback_calls"):
                _add_ai_notice(run_id, "AI reads vendor titles", "fell back to OpenAI",
                               "Anthropic (Claude)", count=int(_kw_fallback["fallback_calls"]),
                               detail=f"Claude did not answer ({_kw_fallback.get('error') or 'no detail'}); "
                                      "those batches were read with OpenAI instead.")
            # MERGED with the AI title reader: the keyword step's abbreviation pairs + attributes become the
            # same data_json["ai_unabbrev"] record the reader used to write, so the matcher reads them LAST,
            # exactly as before, with no extra AI call.  Cached results are written too (the record check is
            # by prompt version, so a resumed run does not rewrite what it already has).
            if ai_extracted:
                try:
                    from services.analytics.brand_extractor import PROMPT_VERSION as _kw_prompt_version
                    from services.analytics.brand_extractor import _selected_provider
                    from services.analytics.matching_core.agents.attr_ai import record_from_keyword_extraction
                    _kw_model = _selected_provider("openai" if scoring_method == "old" else None)[1]
                    _rows_by_idx = {r.row_idx: r for r in original_source_rows}
                    for row_idx, fields in ai_extracted.items():
                        r = _rows_by_idx.get(row_idx)
                        if r is None:
                            continue
                        record_from_keyword_extraction(
                            run_id, row_idx, r.title, r.itemid or "", fields,
                            model=_kw_model, prompt_version=_kw_prompt_version,
                        )
                except Exception as exc:
                    log.exception("Could not keep keyword-step abbreviations for run %s", run_id)
                    _note_step_crash(run_id, "AI reads vendor titles", exc)
            if _handle_control():
                return
 
        # --- AI title cleaning (before Tier 3, if enabled) ------------------
        cleaned_titles: dict[int, str] = {}
        if (ai_clean_titles and os.getenv("OPENAI_API_KEY") and "Title" in search_methods
                and "Title" not in tiers_done and not ai_extracted):
            _update_progress(run_id, phase="Cleaning titles with AI (0/{})".format(len(original_source_rows)))
            with _ai_step(run_id, "AI title cleaning"):
                cleaned_titles = clean_titles_parallel(original_source_rows, run_id)
            if _handle_control():
                return
 
        # Build a version of source_rows with cleaned titles for Tier 3.
        def _rows_for_title_search() -> list[SourceRow]:
            if not cleaned_titles:
                return original_source_rows
            out = []
            for r in original_source_rows:
                if r.row_idx in cleaned_titles:
                    from dataclasses import replace
                    out.append(replace(
                        r,
                        title=cleaned_titles[r.row_idx],
                        search_title=cleaned_titles[r.row_idx],
                    ))
                else:
                    out.append(r)
            return out
 
        # Per-stage timing, logged at the end so /estimate can learn from real runs.
        timings: dict[str, tuple[float, int]] = {}
        _n_upc = len({r.upc.strip() for r in source_rows if r.upc})
        _n_ids = len({r.itemid.strip() for r in source_rows if r.itemid})
        _n_terms = len({t for t in (_clean_search_query(r.search_term)
                                    for r in source_rows if r.search_term) if t})
 
        # --- Tier 1: UPC -----------------------------------------------------
        if "UPC" in search_methods and "UPC" not in tiers_done:
            _t0 = time.monotonic()
            _update_progress(run_id, phase="Tier 1 / UPC batch search")
            tier1, tier1_kw = _tier1_upc(api, original_source_rows, run_id=run_id)
            for ri, items in tier1.items():
                for it in items:
                    candidates_by_row.setdefault(ri, []).append((it, "UPC"))
            # Barcode-unverified keyword hits → vetted by title/brand/size with NO
            # UPC credit (source "UPC-KW").  Lets a same-product listing under a
            # different Amazon barcode surface for review instead of being dropped.
            for ri, items in tier1_kw.items():
                for it in items:
                    candidates_by_row.setdefault(ri, []).append((it, "UPC-KW"))
            _clean_candidate_titles()
            # Score + persist this tier's rows immediately so UPC matches appear
            # in the UI right away (and aren't lost if the user stops later).
            _tier1_rows = set(tier1) | set(tier1_kw)
            _vet_and_store(
                run_id, [r for r in source_rows if r.row_idx in _tier1_rows],
                candidates_by_row, extracted_brands,
                max_rank, min_rank, mode, "Scoring UPC matches", scoring_method,
            )
            timings["upc"] = (time.monotonic() - _t0, _n_upc)
            _mark_tier_done(run_id, "UPC")
            if _handle_control():
                return
 
        # --- Tier 2: Item ID -------------------------------------------------
        if "ItemID" in search_methods and "ItemID" not in tiers_done:
            _t0 = time.monotonic()
            _update_progress(run_id, phase="Tier 2 / Item ID search")
            tier2 = _tier2_itemid(
                api, original_source_rows, run_id=run_id, max_pages=pages_per_title,
            )
            for ri, items in tier2.items():
                for it in items:
                    candidates_by_row.setdefault(ri, []).append((it, "ItemID"))
            _clean_candidate_titles()
            _vet_and_store(
                run_id, [r for r in source_rows if r.row_idx in tier2],
                candidates_by_row, extracted_brands,
                max_rank, min_rank, mode, "Scoring Item ID matches", scoring_method,
            )
            timings["itemid"] = (time.monotonic() - _t0, _n_ids)
            _mark_tier_done(run_id, "ItemID")
            if _handle_control():
                return
 
        # --- Tier 3: Title ---------------------------------------------------
        if "Title" in search_methods and "Title" not in tiers_done:
            _t0 = time.monotonic()
            _update_progress(run_id, phase="Tier 3 / Title search")
            tier3 = _tier3_title(
                api,
                _rows_for_title_search(),
                pages_per_title,
                run_id=run_id,
                extracted_brands=extracted_brands,
            )
            for ri, items in tier3.items():
                for it in items:
                    candidates_by_row.setdefault(ri, []).append(
                        (it, BROAD_TITLE_SOURCE if it.pop("_broad_only", False) else "Title"))
            _clean_candidate_titles()
            _vet_and_store(
                run_id, [r for r in source_rows if r.row_idx in tier3],
                candidates_by_row, extracted_brands,
                max_rank, min_rank, mode, "Scoring title matches", scoring_method,
            )
            timings["title"] = (time.monotonic() - _t0, _n_terms)
            _mark_tier_done(run_id, "Title")
            if _handle_control():
                return
 
        # --- Tier 4: pack & size variants (the product page's "Size" box) -----
        if "Variants" not in tiers_done and candidates_by_row:
            _t0 = time.monotonic()
            _update_progress(run_id, phase="Tier 4 / pack & size variants")
            tier4 = _tier4_variations(api, candidates_by_row, run_id=run_id)
            for ri, items in tier4.items():
                for it in items:
                    candidates_by_row.setdefault(ri, []).append((it, "Variant"))
            if tier4:
                _clean_candidate_titles()
                _vet_and_store(
                    run_id, [r for r in source_rows if r.row_idx in tier4],
                    candidates_by_row, extracted_brands,
                    max_rank, min_rank, mode, "Scoring pack & size variants", scoring_method,
                )
            timings["variants"] = (time.monotonic() - _t0, sum(len(v) for v in tier4.values()))
            _mark_tier_done(run_id, "Variants")
            if _handle_control():
                return

        # Sub-brands learned from Amazon: one MPN on a PDI listing AND a Hygea listing -> Hygea is a PDI brand.
        # Pairs learned earlier were already used while scoring; rows that a NEW pair changes are scored again.
        try:
            from services.analytics.brand_families import ask_ai_about_brands, learn_sub_brands, rows_to_rescore
            _update_progress(run_id, phase="Learning sub-brands from Amazon listings")
            _new_pairs = learn_sub_brands(run_id)
            # pairs Amazon cannot teach (no listing says "Essity"): ask Claude once (BRAND_AI_CHECK=0 = off)
            try:
                _update_progress(run_id, phase="AI brand check")
                with _ai_step(run_id, "AI brand check"):
                    _new_pairs = _new_pairs + ask_ai_about_brands(run_id)
            except Exception as exc:
                log.exception("AI brand check failed for run %s (run continues without it)", run_id)
                _note_step_crash(run_id, "AI brand check", exc)
            if _new_pairs:
                _rows = rows_to_rescore(run_id)
                if _rows:
                    _vet_and_store(
                        run_id, [r for r in source_rows if r.row_idx in _rows],
                        candidates_by_row, extracted_brands, max_rank, min_rank, mode,
                        "Scoring again with learned sub-brands", scoring_method,
                    )
        except Exception:
            log.exception("Sub-brand learning failed for run %s (run continues without it)", run_id)
        if _handle_control():
            return

        # MOVED: the LLM query fallback and the LLM approval verifier no longer run inside the search.  Once the
        # run is Complete, the run page offers them as buttons ("Find missing with AI", "AI audit approvals"),
        # so the user first sees what the normal search found and chooses whether to spend on the rest
        # (start_post_run_ai below).
 
        # Each tier vetted the rows it touched (with the full set of candidates
        # accumulated so far), so every row that produced a candidate has been
        # scored with all its sources by the last tier that touched it.
        # CHANGED: the family pass (dedup + settle proven other variants) once the whole run is scored
        try:
            _update_progress(run_id, phase="Family check (duplicates and variants)")
            from services.analytics.family_pass import run_family_pass
            run_family_pass(run_id)
        except Exception:
            log.exception("Family pass failed for run %d", run_id)
        # unknown color names of this run -> suggestions for the word library.  Part of the AI title reader,
        # which is now folded into vendor keyword generation, so it runs for keyword runs too (it needs an
        # Anthropic key; suggest_color_names simply returns without one).
        if use_ai_reader or ai_clean_titles:
            try:
                from services.analytics.matching_core.agents.attr_ai import suggest_color_names
                with _ai_step(run_id, "AI reads vendor titles" if ai_clean_titles else "AI title reader"):
                    suggest_color_names(run_id)
            except Exception as exc:
                log.exception("Color-name suggestions failed for run %s", run_id)
                _note_step_crash(run_id, "AI title reader (color names)", exc)
        _recompute_run_counts(run_id)
        clear_control(run_id)
        if not is_resume:
            _log_run_timing(run_id, pages_per_title, timings)
        _update_progress(run_id, status="Complete", phase="Done", done=total, total=total)
        _notify_teams_complete(run_id)
 
    except PermissionError as exc:  # SP-API 403 — auth / expired secret / roles
        log.error("Analytics run %s aborted — SP-API 403: %s", run_id, exc)
        _update_progress(
            run_id, status="Error",
            phase=f"SP-API {exc}"[:200],
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Analytics run %s failed", run_id)
        _update_progress(
            run_id, status="Error",
            phase=f"{type(exc).__name__}: {exc}"[:200],
        )
 
 
def _run_query_agent_fallback(
    run_id: int,
    source_rows: list[SourceRow],
    candidates_by_row: dict[int, list[tuple[dict, str]]],
    extracted_brands: dict[int, dict],
    marketplace: str,
) -> tuple[dict[int, str], set[int]]:
    """Use the matcher query agent only when regular retrieval found no candidates."""
    from services.analytics.matching_core.agents.query_agent import create_query_agent
 
    fallback_rows = [row for row in source_rows if not candidates_by_row.get(row.row_idx)]
    if not fallback_rows:
        return {}, set()
    agent = create_query_agent(get_catalog_api(marketplace), run_id=run_id)
    comparison_titles: dict[int, str] = {}
    processed_rows: set[int] = set()
    for row in fallback_rows:
        comparison, fatal = _agent_search_row(agent, run_id, row, extracted_brands, candidates_by_row)
        processed_rows.add(row.row_idx)
        if comparison:
            comparison_titles[row.row_idx] = comparison
        if fatal:
            break                                      # every further row would fail the same way
    return comparison_titles, processed_rows


def _agent_search_row(
    agent: Any,
    run_id: int,
    row: SourceRow,
    extracted_brands: dict[int, dict],
    candidates_by_row: dict[int, list[tuple[dict, str]]],
) -> tuple[str, bool]:
    """Run the query agent for ONE row: save its trace, keep its title reading on the row, append the
    candidates it found.  Returns (comparison title or "", fatal) — fatal = a provider error that retrying
    cannot help (out of credits, usage limit, bad key), so the caller should stop."""
    from services.analytics.matching_core.models import Offer

    from services.analytics.vendor_units import fix_case_count, hint_text, unit_hints
    hint = hint_text(unit_hints(row.raw), row.title or "")
    offer = Offer(
        offer_id=str(row.row_idx),
        title=row.title or None,
        raw_text=row.title or None,
        brand=(extracted_brands.get(row.row_idx) or {}).get("brand") or row.brand or None,
        upc=row.upc or None,
        mpn=row.itemid or None,
        attributes={"vendor_file": hint} if hint else {},
    )
    try:
        candidates, trace = agent.run(offer)
        hit = _ai_error_kind((trace or {}).get("error"))
        if hit and hit[0] in _AI_STOP_KINDS:
            log.warning("Query agent stopped for run %s: %s %s (%s)", run_id, hit[1], hit[0], trace.get("error"))
            _save_query_agent_result(run_id, row.row_idx, trace)
            return "", True
    except Exception as exc:
        trace = {
            "used_agent": True,
            "error": f"{type(exc).__name__}: {exc}"[:500],
            "candidates_found": 0,
        }
        log.exception("Query agent failed for run %s row %s", run_id, row.row_idx)
        _save_query_agent_result(run_id, row.row_idx, trace)
        return "", False
 
    for k in ("comparison_title", "keyword_specs"):            # "24 Count" that is really the case -> "5 Count"
        if trace.get(k):
            trace[k] = fix_case_count(str(trace[k]), row.title or "")
    trace["scoring_title"] = trace.get("comparison_title") or row.title
    comparison = str(trace.get("comparison_title") or "")
    _save_query_agent_result(run_id, row.row_idx, trace)
    # CHANGED: the agent's unabbreviation step also read the title's attributes: keep them on the row
    # (checked against the title), so the attribute reader can use them without a second call
    try:
        from services.analytics.matching_core.agents.attr_ai import record_from_agent_trace
        record_from_agent_trace(run_id, row.row_idx, "", row.itemid or "", trace)
    except Exception:
        log.exception("Could not keep the agent's attributes for run %s row %s", run_id, row.row_idx)
    for candidate in candidates:
        candidates_by_row.setdefault(row.row_idx, []).append((candidate, "Agent"))
    return comparison, False

# --------------------------------------------------------------------------- #
# Post-run AI actions (run page buttons, after the run is Complete)
#   "fallback" = LLM query fallback for the rows the normal search found nothing for
#   "verifier" = LLM approval verifier for the scorer's approvals
# They used to be wizard options that ran inside the search; now the user sees what the normal search found
# first and decides whether to spend on the rest.  Same pattern as the Eligibility check: own status columns
# (post_ai_*), own progress bar on the run page, own Stop; the run itself stays Complete.
# --------------------------------------------------------------------------- #

POST_AI_STEPS = ("fallback", "verifier")
POST_AI_LABELS = {"fallback": "LLM query fallback", "verifier": "LLM approval verifier"}
# Same per-unit assumptions the wizard estimate used (Claude Sonnet 4.6, $3 / $15 per 1M tokens):
#   query fallback ~2,000 input + 150 output tokens per row it searches (up to 2 rounds -> high = x2)
#   verifier       ~500 input + 60 output tokens per approval audited
POST_AI_FALLBACK_COST_ROW = (2000 * 3 + 150 * 15) / 1_000_000
POST_AI_VERIFIER_COST_PAIR = (500 * 3 + 60 * 15) / 1_000_000

_POST_AI_THREADS: dict[int, threading.Thread] = {}
_POST_AI_STOP: dict[int, threading.Event] = {}


def post_run_ai_running(run_id: int) -> bool:
    t = _POST_AI_THREADS.get(int(run_id))
    return bool(t and t.is_alive())


def _set_post_ai(run_id: int, **fields: Any) -> None:
    allowed = ("post_ai_step", "post_ai_status", "post_ai_done", "post_ai_total", "post_ai_message")
    cols = [(f"post_ai_{k}" if not k.startswith("post_ai_") else k, v) for k, v in fields.items()]
    cols = [(k, v) for k, v in cols if k in allowed]
    if not cols:
        return
    with database._LOCK, _with_conn() as conn:
        conn.execute(
            f"UPDATE analytics_runs SET {', '.join(k + '=?' for k, _ in cols)} WHERE id=?",
            [v for _, v in cols] + [run_id],
        )


def clear_orphan_post_ai(run_id: int) -> bool:
    """The DB says a post-run AI step is running but no thread owns it (server restarted): mark it stopped.
    Returns True when something was cleared."""
    if post_run_ai_running(run_id):
        return False
    with database._connect() as conn:
        row = conn.execute("SELECT post_ai_status FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    if row and (row[0] or "") == "running":
        _set_post_ai(run_id, status="stopped", message="Stopped (the server restarted while it was running)")
        return True
    return False


def _load_source_rows(run_id: int) -> list[SourceRow]:
    """The run's vendor rows rebuilt from analytics_catalog_rows (same as resume_run does)."""
    with _with_conn() as conn:
        rows = conn.execute(
            "SELECT row_idx, data_json FROM analytics_catalog_rows WHERE run_id=? ORDER BY row_idx",
            (run_id,),
        ).fetchall()
    out: list[SourceRow] = []
    for r in rows:
        try:
            d = json.loads(r["data_json"] or "{}")
        except (ValueError, TypeError):
            d = {}
        out.append(SourceRow(
            row_idx=r["row_idx"], upc=d.get("upc") or "", upc_original=d.get("upc_original") or "",
            itemid=d.get("itemid") or "",
            title=d.get("title") or "", search_title=d.get("search_title") or "",
            brand=d.get("brand") or "", raw=d.get("raw") or {},
        ))
    return out


def _agent_tried_rows(run_id: int) -> dict[int, bool]:
    """{row_idx: had_error} for rows the query agent already searched."""
    out: dict[int, bool] = {}
    with _with_conn() as conn:
        rows = conn.execute(
            "SELECT row_idx, query_agent_json FROM analytics_catalog_rows "
            "WHERE run_id=? AND query_agent_json IS NOT NULL",
            (run_id,),
        ).fetchall()
    for r in rows:
        try:
            trace = json.loads(r["query_agent_json"] or "null")
        except (TypeError, ValueError):
            trace = None
        if isinstance(trace, dict) and trace.get("used_agent"):
            out[int(r["row_idx"])] = bool(trace.get("error"))
    return out


def _fallback_targets(run_id: int, include_tried: bool = False) -> tuple[list[SourceRow], int, int]:
    """(rows to send, rows with nothing USABLE, rows skipped because the agent already searched them).
    A row counts as covered only when something is Approved or in Review: a row whose every candidate was
    rejected has nothing a person can use, so it is searched again (Kate, 2026-11-30)."""
    with _with_conn() as conn:
        found = {int(r[0]) for r in conn.execute(
            "SELECT DISTINCT row_idx FROM analytics_candidates WHERE run_id=? "
            "AND verdict IN ('verified','review')", (run_id,)).fetchall()}
    tried = _agent_tried_rows(run_id)
    not_found = [r for r in _load_source_rows(run_id) if r.row_idx not in found]
    targets = [r for r in not_found
               if include_tried or r.row_idx not in tried or tried[r.row_idx]]   # errors are retried
    return targets, len(not_found), len(not_found) - len(targets)


def _verifier_pending_count(run_id: int) -> int:
    """Approvals the verifier would audit (same filter as _audit_run_approvals)."""
    with _with_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM analytics_candidates WHERE run_id=? AND verdict='verified' "
            "AND (review_status IS NULL OR review_status='') "
            "AND COALESCE(json_extract(data_json,'$.scores.scorer_verdict'),'')='verified' "
            "AND COALESCE(json_extract(data_json,'$.scores.mpn_brand_match'),0)=0 "
            "AND COALESCE(json_extract(data_json,'$.verification_audit.audited'),0)=0",
            (run_id,),
        ).fetchone()
    return int(row[0] if row else 0)


def post_run_ai_estimate(run_id: int, include_tried: bool = False) -> dict[str, Any]:
    targets, not_found, skipped = _fallback_targets(run_id, include_tried)
    pairs = _verifier_pending_count(run_id)
    # prices from the ledger's real calls for each step; constants only before any history
    from services.analytics.ai_cost import step_call_stats
    _fb = step_call_stats("LLM search (query agent)")
    _vf = step_call_stats("LLM approval verifier")
    _fb_row = _fb["avg_cost_usd"] if _fb else POST_AI_FALLBACK_COST_ROW
    _vf_pair = _vf["avg_cost_usd"] if _vf else POST_AI_VERIFIER_COST_PAIR
    return {
        "fallback": {
            "not_found_rows": not_found,
            "already_tried": skipped,
            "rows_to_send": len(targets),
            "cost_usd": round(len(targets) * (_fb["p10"] if _fb else _fb_row), 4),
            "cost_usd_high": round(len(targets) * (_fb["p90"] if _fb else _fb_row * 2), 4),
            "cost_basis": _fb["basis"] if _fb else "defaults (no history yet)",
        },
        "verifier": {
            "approvals_to_audit": pairs,
            "cost_usd": round(pairs * _vf_pair, 4),
            **({"cost_usd_low": round(pairs * _vf["p10"], 4),
                "cost_usd_high": round(pairs * _vf["p90"], 4)} if _vf else {}),
            "cost_basis": _vf["basis"] if _vf else "defaults (no history yet)",
        },
        "running": post_run_ai_running(run_id),
        "anthropic_key": bool(os.getenv("ANTHROPIC_API_KEY")),
    }


def start_post_run_ai(run_id: int, step: str, include_tried: bool = False) -> tuple[bool, str]:
    """Start one post-run AI step in a background thread.  (False, reason) when it cannot start."""
    if step not in POST_AI_STEPS:
        return False, f"step must be one of {', '.join(POST_AI_STEPS)}"
    if not os.getenv("ANTHROPIC_API_KEY"):
        return False, "Set ANTHROPIC_API_KEY in .env to use the LLM steps"
    clear_orphan_post_ai(run_id)
    if post_run_ai_running(run_id):
        return False, "An AI step is already running for this run"
    from services.analytics.ai_check import is_running as _ai_check_running
    if _ai_check_running(run_id):
        return False, "The AI check of Review items is running for this run; wait for it to finish"
    with _with_conn() as conn:
        row = conn.execute("SELECT status FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        return False, f"Run {run_id} not found"
    if (row[0] or "") != "Complete":
        return False, f"Run is {row[0]} — the AI steps run on a Complete run"
    stop = threading.Event()
    _POST_AI_STOP[int(run_id)] = stop
    _set_post_ai(run_id, step=step, status="running", done=0, total=0,
                 message=f"{POST_AI_LABELS[step]}: starting…")
    target = _post_fallback_job if step == "fallback" else _post_verifier_job
    args = (run_id, stop, include_tried) if step == "fallback" else (run_id, stop)
    thread = threading.Thread(target=target, args=args, daemon=True)
    _POST_AI_THREADS[int(run_id)] = thread
    thread.start()
    return True, ""


def stop_post_run_ai(run_id: int) -> bool:
    """Ask the running step to stop after the current row / pair.  Returns True when one was running."""
    ev = _POST_AI_STOP.get(int(run_id))
    if ev is not None:
        ev.set()
    running = post_run_ai_running(run_id)
    if not running:
        clear_orphan_post_ai(run_id)
    return running


def _run_settings(run_id: int) -> dict[str, Any]:
    with _with_conn() as conn:
        row = conn.execute("SELECT * FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    return dict(row) if row else {}


def _finish_post_ai(run_id: int, step: str, stopped: bool, message: str) -> None:
    """Family pass again (new candidates / changed verdicts), counts, and the final status line."""
    try:
        from services.analytics.family_pass import run_family_pass
        run_family_pass(run_id)
    except Exception:
        log.exception("Family pass after %s failed for run %d", step, run_id)
    _recompute_run_counts(run_id)
    run = _run_settings(run_id)
    total = int(run.get("total_catalog_items") or 0)
    _update_progress(run_id, phase="Done", done=total, total=total)       # _vet_and_store wrote its own phase
    _set_post_ai(run_id, status="stopped" if stopped else "done", message=message)


def _post_fallback_job(run_id: int, stop: threading.Event, include_tried: bool = False) -> None:
    step = "fallback"
    try:
        from services.analytics.matching_core.agents.query_agent import create_query_agent
        run = _run_settings(run_id)
        targets, _not_found, _skipped = _fallback_targets(run_id, include_tried)
        _set_post_ai(run_id, total=len(targets), done=0,
                     message=f"Searching {len(targets):,} rows with nothing usable")
        with database._LOCK, _with_conn() as conn:          # the run page shows the query-agent stats
            conn.execute("UPDATE analytics_runs SET use_query_agent=1 WHERE id=?", (run_id,))
        if not targets:
            _finish_post_ai(run_id, step, False, "Nothing to search: every row has an approved or review candidate")
            return
        adopted = _adopt_family_candidates(run_id, targets, run)
        if adopted:
            targets, _nf, _sk = _fallback_targets(run_id, include_tried)   # adopted rows may be covered now
            _set_post_ai(run_id, total=len(targets),
                         message=f"{adopted} adopted from Amazon families; searching {len(targets):,} rows")
        if not targets:
            _finish_post_ai(run_id, step, False,
                            f"Done: {adopted} candidates adopted from Amazon families, nothing left to search")
            return
        candidates_by_row: dict[int, list[tuple[dict, str]]] = {}
        extracted = _load_extracted_brands(run_id)
        agent = create_query_agent(get_catalog_api(run.get("marketplace") or "US"))
        found = done = 0
        with _ai_step(run_id, POST_AI_LABELS[step]):
            for row in targets:
                if stop.is_set():
                    break
                comparison, fatal = _agent_search_row(agent, run_id, row, extracted, candidates_by_row)
                if candidates_by_row.get(row.row_idx):
                    if run.get("clean_amazon_titles"):
                        _clean_titles_for(run_id, candidates_by_row[row.row_idx])
                    # scored at once, so the row leaves the "Not found" list while the step keeps going
                    _vet_and_store(
                        run_id, [replace(row, title=comparison or row.title)], candidates_by_row, extracted,
                        int(run.get("max_rank") or 0), int(run.get("min_rank") or 0),
                        run.get("vetting_mode") or "cpg", "AI search: scoring",
                        run.get("scoring_method") or "weighted",
                    )
                    found += 1
                done += 1
                _set_post_ai(run_id, done=done,
                             message=f"Searched {done:,}/{len(targets):,} · {found:,} found candidates")
                if fatal:
                    break
        stopped = stop.is_set() or done < len(targets)
        misses = 0 if stopped else _closest_miss_pass(run_id)
        _finish_post_ai(run_id, step, stopped,
                        f"{'Stopped' if stopped else 'Done'}: searched {done:,} of {len(targets):,} rows, "
                        f"{found:,} found candidates"
                        + (f", {adopted} adopted from families" if adopted else "")
                        + (f", {misses} closest misses moved to Review" if misses else ""))
    except Exception as exc:  # noqa: BLE001
        log.exception("Post-run query fallback failed for run %s", run_id)
        _note_step_crash(run_id, POST_AI_LABELS[step], exc)
        _set_post_ai(run_id, status="error", message=f"{type(exc).__name__}: {exc}"[:300])


def _adopt_family_candidates(run_id: int, targets: list[SourceRow], run: dict) -> int:
    """A row with nothing usable tries the listings OTHER rows found that Amazon itself groups with this row's
    own candidates (same parent_asin, one product family: the Colorless roll-on is a family member of the Green
    roll-ons).  No new search: the listings are already in the run; they are scored for this row normally.
    Returns how many were adopted (Kate's family idea, 2026-11-30)."""
    adopted = 0
    try:
        with _with_conn() as conn:
            rows = conn.execute(
                "SELECT row_idx, asin, data_json FROM analytics_candidates WHERE run_id=?", (run_id,)).fetchall()
        parents: dict[int, set[str]] = {}
        by_asin: dict[str, dict] = {}
        on_row: dict[int, set[str]] = {}
        for r in rows:
            try:
                amazon = (json.loads(r["data_json"] or "{}") or {}).get("amazon") or {}
            except Exception:  # noqa: BLE001
                continue
            on_row.setdefault(int(r["row_idx"]), set()).add(r["asin"])
            p = amazon.get("parent_asin") or ""
            if p:
                parents.setdefault(int(r["row_idx"]), set()).add(p)
                by_asin.setdefault(r["asin"], amazon)
        extracted = _load_extracted_brands(run_id)
        for row in targets:
            own = parents.get(row.row_idx) or set()
            if not own:
                continue
            pool = [a for a, am in by_asin.items()
                    if (am.get("parent_asin") or "") in own and a not in on_row.get(row.row_idx, set())]
            if not pool:
                continue
            items = [(dict(by_asin[a]), "Family") for a in pool]
            _vet_and_store(run_id, [row], {row.row_idx: items}, extracted,
                           int(run.get("max_rank") or 0), int(run.get("min_rank") or 0),
                           run.get("vetting_mode") or "cpg", "Family adoption: scoring",
                           run.get("scoring_method") or "weighted")
            adopted += len(pool)
    except Exception:  # noqa: BLE001 - adoption must never break the search step
        log.exception("Family adoption failed for run %s", run_id)
    return adopted


def _closest_miss_pass(run_id: int) -> int:
    """Rows that STILL have nothing usable show their best rejected candidate in Review, clearly labeled, so a
    person sees the nearest miss and knows the row needs hand-searching (no confidence floor by Kate's choice,
    2026-11-30).  Returns how many rows got one."""
    moved = 0
    try:
        targets, _nf, _sk = _fallback_targets(run_id, include_tried=True)
        with database._LOCK, _with_conn() as conn:
            for row in targets:
                best = conn.execute(
                    "SELECT asin, data_json FROM analytics_candidates WHERE run_id=? AND row_idx=? "
                    "AND verdict='not_approved' ORDER BY confidence DESC LIMIT 1",
                    (run_id, row.row_idx)).fetchone()
                if not best:
                    continue
                try:
                    data = json.loads(best["data_json"] or "{}") or {}
                except Exception:  # noqa: BLE001
                    data = {}
                scores = data.setdefault("scores", {})
                scores["closest_miss"] = True
                note = ("Closest miss: the search found nothing better for this row - this is the nearest "
                        "rejected candidate, please check by hand.")
                expl = scores.get("explanation")
                if isinstance(expl, dict):
                    expl["summary"] = f"{expl.get('summary') or ''} {note}".strip()
                elif isinstance(expl, str):
                    scores["explanation"] = f"{expl} {note}".strip()
                else:
                    scores["explanation"] = note
                conn.execute(
                    "UPDATE analytics_candidates SET verdict='review', data_json=? "
                    "WHERE run_id=? AND row_idx=? AND asin=?",
                    (json.dumps(data, ensure_ascii=False), run_id, row.row_idx, best["asin"]))
                moved += 1
    except Exception:  # noqa: BLE001
        log.exception("Closest-miss pass failed for run %s", run_id)
    return moved


def _clean_titles_for(run_id: int, items: list[tuple[dict, str]]) -> None:
    """Amazon item-name extraction for the agent's new candidates, when the run has that option on."""
    titles = [(it.get("title") or "").strip() for it, _ in items
              if (it.get("title") or "").strip() and not it.get("matching_title")]
    if not titles:
        return
    try:
        from services.analytics.data_cleaning.amazon_title_cleaner import clean_amazon_titles
        with _ai_step(run_id, "Amazon title cleanup"):
            cleaned = clean_amazon_titles(titles, run_id=run_id)
    except Exception as exc:  # noqa: BLE001 - titles that weren't cleaned keep the original
        cleaned = getattr(exc, "partial", None) or {}
        log.exception("Amazon-title cleanup failed for run %s (post-run search)", run_id)
        _note_title_cleanup_failure(run_id, exc)
    for it, _ in items:
        t = (it.get("title") or "").strip()
        if t in cleaned:
            it["matching_title"] = cleaned[t]


def _post_verifier_job(run_id: int, stop: threading.Event) -> None:
    step = "verifier"
    try:
        run = _run_settings(run_id)
        with database._LOCK, _with_conn() as conn:          # the run page shows the verifier stats
            conn.execute("UPDATE analytics_runs SET use_llm_verifier=1 WHERE id=?", (run_id,))
        state = {"total": 0}

        def _progress(done: int, total: int) -> None:
            state["total"] = total
            _set_post_ai(run_id, done=done, total=total, message=f"Audited {done:,}/{total:,} approvals")

        with _ai_step(run_id, POST_AI_LABELS[step]):
            n = _audit_run_approvals(run_id, run.get("scoring_method") or "weighted",
                                     run.get("vetting_mode") or "cpg", stop_event=stop, progress_cb=_progress)
        stopped = stop.is_set() or n < state["total"]
        _finish_post_ai(run_id, step, stopped,
                        f"{'Stopped' if stopped else 'Done'}: audited {n:,} of {state['total']:,} approvals"
                        if state["total"] else "Nothing to audit: no unaudited approvals")
    except Exception as exc:  # noqa: BLE001
        log.exception("Post-run approval verifier failed for run %s", run_id)
        _note_step_crash(run_id, POST_AI_LABELS[step], exc)
        _set_post_ai(run_id, status="error", message=f"{type(exc).__name__}: {exc}"[:300])
