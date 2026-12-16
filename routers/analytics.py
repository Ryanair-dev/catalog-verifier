"""
Analytics tab (Offer Analysis) — FastAPI router.

Endpoints
---------
POST /api/analytics/preview  — upload file, return first N raw rows so the
                              wizard can show the header-row picker.
POST /api/analytics/runs     — create a run from the wizard payload + file,
                              kick off the 3-tier SP-API search + vetting
                              in a background thread.
GET  /api/analytics/runs     — list runs (newest first) for the history
                              table in the Analytics tab.
GET  /api/analytics/runs/{id}
                             — single run detail (progress + counts + the
                              first 200 candidates so the UI can render
                              a result grid without a second round-trip).
GET  /api/analytics/status   — shallow SP-API credentials probe.

The heavy lifting lives in `services.analytics.runner` — this router is
just the HTTP glue.
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
from statistics import median
from typing import Any

from fastapi import APIRouter, Body, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.cell import WriteOnlyCell

from services import database
from services.file_parser import parse_raw_rows as _parse_raw_rows_shared, get_sheet_names as _get_sheet_names
from services.safety import clamp_int, read_upload_limited, safe_spreadsheet_row
from services.analytics import parse_source_rows, start_analytics_run
from pydantic import BaseModel
from services.analytics.runner import (
    _clean_search_query,
    clear_orphan_post_ai,
    post_run_ai_estimate,
    start_post_run_ai,
    stop_post_run_ai,
    request_pause,
    request_stop,
    resume_run,
    start_rescore,
    _tier1_upc,
    _tier2_itemid,
    _tier3_title,
    _normalize_source_rows,
    normalize_amazon_item,
    AUTO_APPROVE,
    REVIEW_FLOOR,
)
from services.analytics.matching_core.adapter import SCORING_METHODS, score_pair
from services.analytics.parser import SourceRow as _SourceRow
from services.analytics.ai_check import start_ai_check, stop_ai_check, is_running as ai_check_running, estimate_cost as ai_check_cost
from services.analytics.vision_check import (start_vision_check, stop_vision_check,
                                             is_running as vision_running,
                                             estimate_cost as vision_cost, count_eligible as vision_count)
from services.analytics.eligibility_check import (
    start_eligibility_check, stop_eligibility_check,
    is_running as elig_check_running, approved_review_asins,
)
from services.spapi import sp_api_configured, get_catalog_api, get_multi_store_catalog_api
from services.storage_fees import extract_dimensions, calc_storage_fee

import logging
 
from services.analytics.file_validation import (
    CatalogRejected,
    MAX_CATALOG_ROWS,
    SUPPORTED_EXTENSIONS,
    check_row_limit,
    describe_parse_error,
    sniff_file,
    validate_catalog,
)
from services.safety import _max_upload_bytes
 
log = logging.getLogger(__name__)

router = APIRouter(prefix="/analytics")


# --------------------------------------------------------------------------- #
# Raw-row file preview — NO header assumption.
# --------------------------------------------------------------------------- #

EST_SEC_PER_CALL    = (0.6, 0.85, 1.5)     # report: 0.83 s/row at ~1 call/row; limiter floor 0.5
EST_PAGE_SLEEP      = 0.6                  # runner sleeps this between pages / keyword fallbacks
EST_UPC_MISS_RATE   = (0.05, 0.15, 0.35)   # no figure in the report, still a guess

EST_AGENT_RATE = {
    "upc":  (0.01, 0.05, 0.25),
    "id":   (0.10, 0.16, 0.25),
    "none": (0.75, 0.89, 0.95),
}

EST_AGENT_SEC = {"upc": 12.0, "id": 5.0, "none": 12.5}
EST_AGENT_COST_ROW  = (0.0030, 0.0045, 0.0083)

EST_APPROVE_RATE    = (0.10, 0.35, 0.80)   
EST_VERIFIER_SEC    = 2.5                  
EST_CLEAN_SEC_ROW   = 0.3                  
EST_SCORING_SEC_ROW = (0.03, 0.08, 0.20)   
CAL_SPREAD          = (0.75, 1.0, 1.4)     

SECONDS_PER_CALL = 1.0   
MISS_RATE = 0.15         
_PREVIEW_LIMIT = 25
MAX_PAGE_SIZE = 1000
_AMZ_BRAND_EXPR = (
    "COALESCE(json_extract(data_json,'$.amazon.brand'), "
    "json_extract(data_json,'$.amazon.manufacturer'))"
)

MAX_TITLE_PAGES = 100   


def _parse_raw_rows(filename: str, data: bytes, sheet_name: str = "") -> list[list[Any]]:
    return _parse_raw_rows_shared(filename, data, sheet_name=sheet_name)


@router.post("/preview")
async def analytics_preview(
    catalog_file: UploadFile = File(...),
    sheet_name: str = Form(""),
) -> dict[str, Any]:
    """Return the first N raw rows so the wizard can render a header-row picker.
 
    Also returns ``sheets`` (sheet names for Excel workbooks) so the wizard can offer
    a sheet selector. Pass ``sheet_name`` to re-preview a specific sheet.
    Bad files are rejected here with a message a person can act on.
    """
    filename = catalog_file.filename or ""
    try:
        data = await read_upload_limited(catalog_file)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read upload: {exc}")
 
    try:
        sniff_file(filename, data)
        sheets = _get_sheet_names(filename, data)
        # Read a NAMED sheet, never "whatever tab Excel saved as active": the preview labels and
        # the run reads it by name, so an unnamed read showed one sheet and ran another (P&G file:
        # active tab PLOG, 102 cols, vs first tab Offer, 13 cols -- 2026-12-01). First sheet, as Create SKUs does.
        resolved_sheet = sheet_name if (sheet_name and sheet_name in sheets) else (sheets[0] if sheets else "")
        rows = _parse_raw_rows(filename, data, sheet_name=resolved_sheet)
        if not rows:
            raise CatalogRejected("File appears to be empty.")
        # slack = junk rows above the header; the exact check runs when the run is created
        check_row_limit(len(rows), slack=1000)
    except CatalogRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Preview failed for %s", filename)
        raise HTTPException(status_code=400, detail=describe_parse_error(exc, filename))
 
    preview = rows[:_PREVIEW_LIMIT]
    normalised = []
    max_cols = 0
    for i, r in enumerate(preview):
        cells = [("" if c is None else str(c)) for c in r]
        max_cols = max(max_cols, len(cells))
        normalised.append({"row_number": i + 1, "cells": cells})
    for row in normalised:
        if len(row["cells"]) < max_cols:
            row["cells"] += [""] * (max_cols - len(row["cells"]))
 
    # The active sheet name: prefer the requested one, otherwise the first sheet.
    active_sheet = resolved_sheet or (sheets[0] if sheets else "")
 
    return {
        "filename": filename,
        "size": len(data),
        "total_rows": len(rows),
        "max_rows": MAX_CATALOG_ROWS,
        "rows": normalised,
        "max_cols": max_cols,
        "sheets": sheets,
        "active_sheet": active_sheet,
    }

@router.get("/limits")
def analytics_limits() -> dict[str, Any]:
    return {
        "formats": list(SUPPORTED_EXTENSIONS),
        "max_upload_mb": _max_upload_bytes() // (1024 * 1024),
        "max_rows": MAX_CATALOG_ROWS,
    }


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #


@router.get("/status")
def analytics_status() -> dict[str, Any]:
    return {"sp_api_configured": sp_api_configured()}


# --------------------------------------------------------------------------- #
# Runs list + detail
# --------------------------------------------------------------------------- #


def _decode_search_methods(value: Any) -> Any:
    if not value:
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


@router.get("/runs")
def list_analytics_runs() -> list[dict[str, Any]]:
    """Return every analytics run, newest first. Shape matches the UI's expectations."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, name, marketplace, search_methods, pages_per_title,
                   ai_clean_titles, total_catalog_items, total_candidates_found,
                   verified_count, review_count, not_approved_count,
                   status, progress_phase, progress_done, progress_total,
                   max_rank, min_rank, vetting_mode, scoring_method,
                   use_query_agent, use_llm_verifier, use_ai_reader, ai_notices,
                   ai_check_status, ai_check_done, ai_check_total,
                   image_check_status, image_check_done, image_check_total,
                   elig_check_status, elig_check_done, elig_check_total,
                   created_at, updated_at
            FROM analytics_runs
            ORDER BY created_at DESC
            """
        ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["search_methods"] = _decode_search_methods(d.get("search_methods"))
        out.append(d)
    return out


@router.get("/runs/{run_id}")
def get_run_detail(
    run_id: int,
    limit: int = 200,
    offset: int = 0,
    verdict: str = "",
    max_rank: int = 0,
    ai_verdict: str = "",
    image_verdict: str = "",
    search: str = "",
    base_suspects: int = 0,
) -> dict[str, Any]:
    """
    Return a single run row + up to `limit` candidates.

    max_rank: when > 0, only return candidates whose sales_rank <= max_rank
              (or whose rank is unknown/null). Pass 0 to disable.
    ai_verdict: when set (approve|reject|uncertain), filter candidates by
                ai_verdict and return ai_filtered_count in the response.
    image_verdict: when set, only candidates the AI image check answered
      ("problems": only 'different' and 'cant_tell' rows):
                "checked" = any answer, or one of same|different|cant_tell|no_image|error.
    search: when set, filter candidates server-side by ASIN (exact, case-insensitive)
            or by partial match against the amazon title stored in data_json.
    """
    limit = clamp_int(limit, 1, MAX_PAGE_SIZE, 200)
    offset = max(0, int(offset or 0))
    search = (search or "").strip()

    # The two run-wide clean-ups below (verdict restore here, high-confidence promotion
    # further down) scan every candidate's data_json under the write lock; skip them
    # when the run has not changed since they last ran (see _FIXUPS_DONE).
    with database._connect() as conn:
        fixups_due = _FIXUPS_DONE.get(run_id) != _run_fingerprint(conn, run_id)

    # Earlier Analytics builds let legacy post-score rules rewrite selected
    # matcher verdicts. Restore the scorer's recorded result, except where an
    # explicit user decision or a flagged LLM audit is present.
    if fixups_due:
        with database._LOCK, database._connect() as conn:
            restored = conn.execute(
                "UPDATE analytics_candidates SET "
                "verdict=json_extract(data_json,'$.scores.scorer_verdict'), "
                "review_status=CASE WHEN review_status='ASIN Exclusivity' THEN '' "
                "ELSE review_status END, "
                "data_json=json_remove(json_set(data_json,'$.verdict',"
                "json_extract(data_json,'$.scores.scorer_verdict')),"
                "'$.scores.category_mismatch','$.scores.media_format_mismatch') "
                "WHERE run_id=? "
                "AND COALESCE(json_extract(data_json,'$.scores.scoring_method'),'') "
                "IN ('weighted','cascade','classifier') "
                "AND COALESCE(json_extract(data_json,'$.scores.scorer_verdict'),'') "
                "IN ('verified','review','not_approved') "
                "AND (review_status IS NULL OR review_status='' "
                "OR review_status='ASIN Exclusivity') "
                "AND COALESCE(json_extract(data_json,'$.verification_audit.flagged'),0)=0 "
                "AND (verdict != json_extract(data_json,'$.scores.scorer_verdict') "
                "OR review_status='ASIN Exclusivity')",
                (run_id,),
            )
            if restored.rowcount:
                _recompute_run_counts(conn, run_id)

    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT * FROM analytics_runs WHERE id=?", (run_id,),
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        run_d = dict(run)
        run_d["search_methods"] = _decode_search_methods(run_d.get("search_methods"))

        # Catalog rows are only needed for the initial full-data load.
        # Verdict-filtered fetches skip them — the client already has them.
        if not verdict:
            rows = conn.execute(
                "SELECT row_idx, data_json, extracted_json, query_agent_json FROM analytics_catalog_rows "
                "WHERE run_id=? ORDER BY row_idx",
                (run_id,),
            ).fetchall()
            catalog_rows = []
            for row in rows:
                catalog_row = json.loads(row["data_json"])
                try:
                    catalog_row["extracted"] = json.loads(row["extracted_json"] or "{}")
                except (ValueError, TypeError):
                    catalog_row["extracted"] = {}
                try:
                    catalog_row["query_agent"] = json.loads(row["query_agent_json"] or "null")
                except (ValueError, TypeError):
                    catalog_row["query_agent"] = None
                catalog_rows.append(catalog_row)
        else:
            catalog_rows = []

        rank_clause   = "AND (sales_rank IS NULL OR sales_rank <= ?)" if max_rank > 0 else ""
        # Permanent pre-run rank exclusion: always hide items outside the range
        # set when the run was created, regardless of the toolbar filter.
        # Uses inline integers (not placeholders) since these come from our DB.
        # max_rank: null BSR passes (new/unsold listings may lack BSR).
        # min_rank: null BSR is also excluded — a floor means "only ranked items".
        _run_max_r = int(run_d.get("max_rank") or 0)
        _run_min_r = int(run_d.get("min_rank") or 0)
        _run_rank_clause = ""
        if _run_max_r > 0:
            _run_rank_clause += f" AND (sales_rank IS NULL OR sales_rank <= {_run_max_r})"
        if _run_min_r > 0:
            _run_rank_clause += f" AND sales_rank IS NOT NULL AND sales_rank >= {_run_min_r}"
        ai_clause     = "AND ai_verdict=?" if ai_verdict else ""
        image_clause  = ("AND image_verdict IS NOT NULL" if image_verdict == "checked"
                         else "AND image_verdict IN ('different','cant_tell')" if image_verdict == "problems"
                         else "AND image_verdict=?" if image_verdict else "")
        # Server-side search: exact ASIN match first; otherwise title LIKE.
        # The amazon title lives inside data_json — use json_extract so we
        # don't need to load the full blob.  ASIN column is indexed so the
        # exact-match branch is fast even on 74k rows.
        search_clause = (
            "AND (UPPER(asin) = UPPER(?) OR "
            "json_extract(data_json,'$.amazon.title') LIKE ? ESCAPE '\\')"
        ) if search else ""
        select_cols = (
            "row_idx, asin, sources, confidence, verdict, amz_pack, "
            "sales_rank, review_status, ai_verdict, ai_reasoning, "
            "image_verdict, image_reason, "
            "eligibility_status, storage_fee, storage_fee_peak, data_json"
        )

        def _base(extra: list) -> list:
            p: list = [run_id]
            if verdict:
                p.append(str(verdict))
            if max_rank > 0:
                p.append(int(max_rank))
            if ai_verdict:
                p.append(str(ai_verdict))
            if image_verdict and image_verdict not in ("checked", "problems"):
                p.append(str(image_verdict))
            if search:
                p.append(search)                        # exact ASIN match
                p.append(f"%{search.replace('%','\\%').replace('_','\\_')}%")  # LIKE title
            p.extend(extra)
            return p

        verdict_clause = "AND verdict=?" if verdict else ""
        where = f"WHERE run_id=? {verdict_clause} {_run_rank_clause} {rank_clause} {ai_clause} {image_clause} {search_clause}"

        # Total count for this filter combination (used for pagination when
        # ai_verdict is active so the client knows the real total).
        ai_filtered_count: int | None = None
        if ai_verdict:
            cnt_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM analytics_candidates {where}",
                _base([]),
            ).fetchone()
            ai_filtered_count = cnt_row["cnt"] if cnt_row else 0

        # Per-verdict AI counts scoped to the current verdict tab (ignores the
        # ai_verdict filter so all three buckets are always returned).
        where_no_ai = f"WHERE run_id=? {verdict_clause} {_run_rank_clause} {rank_clause}"
        ai_counts_params: list = [run_id]
        if verdict:
            ai_counts_params.append(str(verdict))
        if max_rank > 0:
            ai_counts_params.append(int(max_rank))
        ai_count_rows = conn.execute(
            f"SELECT ai_verdict, COUNT(*) AS cnt FROM analytics_candidates "
            f"{where_no_ai} AND ai_verdict IS NOT NULL GROUP BY ai_verdict",
            ai_counts_params,
        ).fetchall()
        ai_verdict_counts = {r["ai_verdict"]: r["cnt"] for r in ai_count_rows}

        # "Barcode DB suspects" filter: candidates where the public barcode database DISAGREES
        # with the verdict - rejected but the DB says same product (a false-negative suspect), or
        # approved/review but the DB says a different product.  The name comparison cannot run in
        # SQL, so the tab's keys are walked once in Python and the page is picked from the result.
        base_suspects_count: int | None = None
        pair_params: list = []
        if base_suspects:
            from services.analytics.upc_lookup import get_cached, titles_agree
            src_upc = {
                r["row_idx"]: (json.loads(r["data_json"] or "{}").get("upc") or "")
                for r in conn.execute(
                    "SELECT row_idx, data_json FROM analytics_catalog_rows WHERE run_id=?",
                    (run_id,),
                ).fetchall()
            }
            db_titles: dict[str, str | None] = {}
            keys = conn.execute(
                f"SELECT row_idx, asin, verdict, "
                f"COALESCE(json_extract(data_json,'$.amazon.matching_title'), "
                f"json_extract(data_json,'$.amazon.title'), '') AS amz_title "
                f"FROM analytics_candidates {where} "
                f"ORDER BY confidence DESC, row_idx, asin",
                _base([]),
            ).fetchall()
            suspects: list[tuple[int, str]] = []
            for k in keys:
                upc = src_upc.get(k["row_idx"]) or ""
                if upc not in db_titles:
                    info = get_cached(upc) or {}
                    db_titles[upc] = info.get("title") if info.get("state") == "found" else None
                title = db_titles[upc]
                if not title:
                    continue
                agree = titles_agree(title, k["amz_title"] or "")
                rejected = (k["verdict"] or "") == "not_approved"
                if (agree == "ok" and rejected) or (agree == "conflict" and not rejected):
                    suspects.append((k["row_idx"], k["asin"]))
            base_suspects_count = len(suspects)
            page_pairs = suspects[offset:offset + limit]
            if page_pairs:
                where += " AND (" + " OR ".join("(row_idx=? AND asin=?)" for _ in page_pairs) + ")"
                pair_params = [x for pair in page_pairs for x in pair]
            else:
                where += " AND 1=0"
        cand_rows = conn.execute(
            f"SELECT {select_cols} FROM analytics_candidates {where} "
            f"ORDER BY confidence DESC, row_idx, asin LIMIT ? OFFSET ?",
            _base(pair_params + [limit, 0 if base_suspects else offset]),
        ).fetchall()

    # Barcode-DB hint per returned candidate (cache-only, page rows only): the single source of
    # truth for the UI's marks AND the suspects filter, so they can never disagree.
    _src_upc: dict[int, str] = {}
    _db_titles: dict[str, str] = {}
    _agree = None
    if cand_rows:
        try:
            from services.analytics.upc_lookup import get_cached, titles_agree as _agree
            with database._connect() as conn2:
                _src_upc = {
                    r[0]: (json.loads(r[1] or "{}").get("upc") or "")
                    for r in conn2.execute(
                        "SELECT row_idx, data_json FROM analytics_catalog_rows WHERE run_id=?",
                        (run_id,),
                    ).fetchall()
                }
        except Exception:  # noqa: BLE001 - hints only, never break the page
            _agree = None

    candidates: list[dict] = []
    for c in cand_rows:
        d = dict(c)
        try:
            d["sources"] = json.loads(d.get("sources") or "[]")
        except (ValueError, TypeError):
            d["sources"] = []
        try:
            d["data"] = json.loads(d.pop("data_json") or "{}")
        except (ValueError, TypeError):
            d["data"] = {}
        if _agree is not None:
            upc_key = _src_upc.get(d.get("row_idx")) or ""
            if upc_key not in _db_titles:
                cached = get_cached(upc_key) or {}
                _db_titles[upc_key] = (cached.get("title") or "") if cached.get("state") == "found" else ""
            if _db_titles[upc_key]:
                amz = (d.get("data") or {}).get("amazon") or {}
                d["base_db_title"] = _db_titles[upc_key]
                d["base_agree"] = _agree(_db_titles[upc_key],
                                         amz.get("matching_title") or amz.get("title") or "")
        # Expose sales_rank at the top level for the UI; also pull from
        # data.amazon.sales_rank for rows that predate the column migration.
        if d.get("sales_rank") is None:
            amz = (d.get("data") or {}).get("amazon") or {}
            sr = amz.get("sales_rank")
            if sr is not None:
                d["sales_rank"] = sr
        candidates.append(d)

    # ASIN conflict map: query ALL candidates for this run (ignoring the current
    # verdict/rank filter) so we catch conflicts even when a filter is active.
    # An ASIN matched to more than one distinct catalog row means different
    # catalog entries resolved to the same Amazon product — almost always a
    # sign that the vendor catalog contains duplicate SKUs that slipped through
    # dedup (e.g. same item with different UPCs) or a genuine ambiguous match.
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        # Only rows where the listing is Approved or in Review: the same ASIN correctly REJECTED under
        # other rows (the other catheter sizes, the other pack counts) is the system working, not a conflict
        # (03.12; the badge used to count every candidate row and cried wolf on clean approvals)
        all_asin_rows = conn.execute(
            f"SELECT DISTINCT asin, row_idx FROM analytics_candidates "
            f"WHERE run_id=? AND verdict IN ('verified', 'review') {_run_rank_clause}",
            (run_id,),
        ).fetchall()
    asin_to_rows: dict[str, list[int]] = {}
    for r in all_asin_rows:
        asin_to_rows.setdefault(r["asin"], []).append(r["row_idx"])
    asin_conflicts = {
        asin: sorted(set(row_idxs))
        for asin, row_idxs in asin_to_rows.items()
        if len(set(row_idxs)) > 1
    }

    # ASIN conflicts are surfaced to the user as an informational "⚠ Conflict"
    # badge (via `asin_conflicts` in the response) but no longer downgrade the
    # verdict.  Per the user's rule, a candidate scoring >= the auto-approve
    # threshold is a confirmed match and belongs in Approved even when the same
    # ASIN was matched to more than one catalog row — which in this catalog is
    # almost always a vendor-side duplicate (same product, two SKUs/UPCs).  The
    # badge still lets the user spot and manually discard a genuine ambiguous
    # match.  (Previously this loop capped conflicted verified items to Review
    # and persisted that downgrade, stranding 90%+ matches on the Review tab.)
    _to_conflict_cap: list[tuple[int, str]] = []  # retained for the refresh guard; cap disabled

    # Defensive promotion: a legacy-scored candidate stored as "not_approved" with confidence
    # >= REVIEW_FLOOR but no hard-reject flag and no valid BSR cap is in an
    # inconsistent state. Promote to "review" AND persist to DB so the verdict
    # tabs stay consistent (previously in-memory-only, which caused the item to
    # vanish from both "Not Approved" and "Review" tabs since the DB still said
    # not_approved but the response said review).
    _run_max_r = int(run_d.get("max_rank") or 0)
    _run_min_r = int(run_d.get("min_rank") or 0)
    _HARD_REJECT_FLAGS = frozenset([
        "size_mismatch", "gender_mismatch", "color_mismatch",
        "category_mismatch", "media_format_mismatch",
        "count_mismatch", "scent_mismatch", "shade_mismatch",
        "apparel_size_mismatch",
    ])
    _to_promote: list[tuple[int, str]] = []   # (row_idx, asin) pairs to fix in DB
    for c in candidates:
        if c.get("verdict") != "not_approved":
            continue
        if (c.get("review_status") or "").strip():
            continue  # respect manual decisions
        conf_val = float(c.get("confidence") or 0)
        if conf_val < REVIEW_FLOOR:
            continue
        sc = (c.get("data") or {}).get("scores") or {}
        if sc.get("scoring_method") in SCORING_METHODS:
            continue
        if any(sc.get(f) for f in _HARD_REJECT_FLAGS):
            continue
        rank = c.get("sales_rank")
        bsr_capped = (
            (_run_max_r > 0 and rank is not None and int(rank) > _run_max_r) or
            (_run_min_r > 0 and rank is not None and int(rank) < _run_min_r)
        )
        if bsr_capped:
            continue
        c["verdict"] = "review"
        c["auto_promoted"] = True
        _to_promote.append((c["row_idx"], c["asin"]))

    # Persist promotions to DB in one batch so subsequent requests are consistent.
    if _to_promote:
        with database._LOCK, database._connect() as conn:
            conn.executemany(
                "UPDATE analytics_candidates SET verdict='review' "
                "WHERE run_id=? AND row_idx=? AND asin=? AND verdict='not_approved' "
                "AND (review_status IS NULL OR review_status = '')",
                [(run_id, row_idx, asin) for row_idx, asin in _to_promote],
            )
        # Re-sync run-level counts and patch run_d so the tab badges in THIS
        # response already reflect the promoted items (run_d was fetched before
        # the update, so review_count / not_approved_count are stale otherwise).
        with database._LOCK, database._connect() as conn:
            updated = _recompute_run_counts(conn, run_id)
        run_d.update(updated)

    # High-confidence promotion (run-wide): any legacy-scored candidate stored as "review"
    # with confidence >= AUTO_APPROVE and no hard-reject / pack mismatch / BSR
    # violation is a confirmed match.  The user's rule is explicit — confidence
    # >= 90 always belongs in Approved.  Such items are in Review only because an
    # earlier version conflict-capped them (now disabled) or they predate the
    # current scorer.  A single bulk UPDATE promotes them across the WHOLE run
    # (not just the current page) so the fix is complete in one load.  Manual /
    # AI decisions (non-empty review_status) are always respected.  Hard-reject
    # and pack flags live in data_json.scores, so they're checked via
    # json_extract; sales_rank is a real column for the BSR guard.
    _hard_reject_sql = " ".join(
        f"AND COALESCE(json_extract(data_json,'$.scores.{_f}'),0)=0"
        for _f in _HARD_REJECT_FLAGS
    )
    _to_verify = False
    if fixups_due:
        with database._LOCK, database._connect() as conn:
            _verify_cur = conn.execute(
                f"UPDATE analytics_candidates SET verdict='verified' "
                f"WHERE run_id=? AND verdict='review' "
                f"  AND (review_status IS NULL OR review_status='') "
                f"  AND confidence >= ? "
                f"  AND COALESCE(json_extract(data_json,'$.scores.scoring_method'),'') "
                f"      NOT IN ('weighted','cascade','classifier') "
                f"  {_hard_reject_sql} "
                f"  AND COALESCE(json_extract(data_json,'$.scores.pack_mismatch'),0)=0 "
                f"  AND NOT (? > 0 AND sales_rank IS NOT NULL AND sales_rank > ?) "
                f"  AND NOT (? > 0 AND sales_rank IS NOT NULL AND sales_rank < ?)",
                (run_id, float(AUTO_APPROVE),
                 _run_max_r, _run_max_r, _run_min_r, _run_min_r),
            )
            _to_verify = bool(_verify_cur.rowcount and _verify_cur.rowcount > 0)

    if _to_verify:
        # Reflect the promotion in the current page's in-memory candidates so
        # THIS response is consistent with the DB write above.
        for c in candidates:
            if c.get("verdict") != "review":
                continue
            if (c.get("review_status") or "").strip():
                continue
            if float(c.get("confidence") or 0) < AUTO_APPROVE:
                continue
            sc = (c.get("data") or {}).get("scores") or {}
            if sc.get("scoring_method") in SCORING_METHODS:
                continue
            if any(sc.get(f) for f in _HARD_REJECT_FLAGS) or sc.get("pack_mismatch"):
                continue
            rank = c.get("sales_rank")
            if (_run_max_r > 0 and rank is not None and int(rank) > _run_max_r) \
               or (_run_min_r > 0 and rank is not None and int(rank) < _run_min_r):
                continue
            c["verdict"] = "verified"
            c["auto_verified"] = True
        with database._LOCK, database._connect() as conn:
            updated = _recompute_run_counts(conn, run_id)
        run_d.update(updated)

    if fixups_due:
        with database._connect() as conn:
            _FIXUPS_DONE[run_id] = _run_fingerprint(conn, run_id)

    # If conflict-cap / auto-promotion / high-conf promotion wrote new verdict
    # changes, the ai_verdict_counts computed inside the initial DB block is
    # stale (it was computed before those writes).  Refresh it so the scoped
    # counts the client stores in tabPageData match the actual DB state.
    if _to_conflict_cap or _to_promote or _to_verify:
        _ai_cnt_params: list = [run_id]
        _vc = f"AND verdict=?" if verdict else ""
        if verdict:
            _ai_cnt_params.append(str(verdict))
        if max_rank > 0:
            _ai_cnt_params.append(int(max_rank))
        _rc = f"AND (sales_rank IS NULL OR sales_rank <= ?)" if max_rank > 0 else ""
        with database._connect() as _rc_conn:
            _rc_conn.row_factory = sqlite3.Row
            _fresh_rows = _rc_conn.execute(
                f"SELECT ai_verdict, COUNT(*) AS cnt FROM analytics_candidates "
                f"WHERE run_id=? {_vc} {_rc} AND ai_verdict IS NOT NULL "
                f"GROUP BY ai_verdict",
                _ai_cnt_params,
            ).fetchall()
        ai_verdict_counts = {r["ai_verdict"]: r["cnt"] for r in _fresh_rows}

    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        agent_trace_rows = conn.execute(
            "SELECT query_agent_json FROM analytics_catalog_rows "
            "WHERE run_id=? AND query_agent_json IS NOT NULL",
            (run_id,),
        ).fetchall()
        # Verifier counts read every candidate's data_json, so they are kept per run until the
        # run's fingerprint changes (the verifier recomputes run counts every 10 audits, which
        # bumps updated_at).  Only rows that carry an audit at all are read (substring pre-filter).
        fp_now = _FIXUPS_DONE.get(run_id)
        cached_verifier = _VERIFIER_STATS.get(run_id)
        audit_rows = None
        if not (fp_now and cached_verifier and cached_verifier[0] == fp_now):
            audit_rows = conn.execute(
                "SELECT data_json FROM analytics_candidates WHERE run_id=? "
                "AND data_json LIKE '%\"verification_audit\"%'",
                (run_id,),
            ).fetchall()

    query_stats = {
        "offers_attempted": 0, "offers_with_results": 0, "llm_calls": 0,
        "tokens_in": 0, "tokens_out": 0, "api_calls": 0,
        "candidates_found": 0, "errors": 0,
    }
    for trace_row in agent_trace_rows:
        try:
            trace = json.loads(trace_row["query_agent_json"] or "{}")
        except (TypeError, ValueError):
            continue
        query_stats["offers_attempted"] += 1
        query_stats["offers_with_results"] += int(bool(trace.get("candidates_found")))
        query_stats["llm_calls"] += int(trace.get("llm_calls") or 0)
        query_stats["tokens_in"] += int(trace.get("tokens_in") or 0)
        query_stats["tokens_out"] += int(trace.get("tokens_out") or 0)
        query_stats["api_calls"] += int(trace.get("api_calls") or 0)
        query_stats["candidates_found"] += int(trace.get("candidates_found") or 0)
        query_stats["errors"] += int(bool(trace.get("error")))
    query_cost = (
        query_stats["tokens_in"] * 0.003 + query_stats["tokens_out"] * 0.015
    ) / 1000
    query_stats["cost_usd_est"] = round(query_cost, 4)
    query_stats["cost_per_10_offers_usd_est"] = round(
        query_cost / query_stats["offers_attempted"] * 10,
        4,
    ) if query_stats["offers_attempted"] else 0.0

    if audit_rows is None:
        verifier_stats = dict(cached_verifier[1])
    else:
        verifier_stats = {"approvals_audited": 0, "flagged": 0, "errors": 0}
        for audit_row in audit_rows:
            try:
                data = json.loads(audit_row["data_json"] or "{}")
                audit = data.get("verification_audit") or {}
            except (TypeError, ValueError):
                continue
            verifier_stats["approvals_audited"] += int(bool(audit.get("audited")))
            verifier_stats["flagged"] += int(bool(audit.get("flagged")))
            verifier_stats["errors"] += int(bool(audit.get("error")))
        if fp_now:
            _VERIFIER_STATS[run_id] = (fp_now, dict(verifier_stats))
    run_d["agent_stats"] = {
        "query_agent": query_stats,
        "llm_verifier": verifier_stats,
    }
    if run_d.get("clean_amazon_titles"):
        from services.analytics.data_cleaning.amazon_title_cleaner import run_usage
        run_d["amazon_title_cleaning_usage"] = run_usage(run_id)
    # AI provider problems during the run (out of credits, rate limit, bad key, outage) for the run page banner
    try:
        notices = json.loads(run_d.get("ai_notices") or "[]")
    except (TypeError, ValueError):
        notices = []
    run_d["ai_notices"] = notices if isinstance(notices, list) else []

    # Post-run AI step left "running" by a server restart -> stopped, so the page does not spin forever
    if run_d.get("post_ai_status") == "running" and clear_orphan_post_ai(run_id):
        run_d["post_ai_status"] = "stopped"

    # Vendor rows with NO candidate yet (the run page's "Not found" list; shrinks live while the AI search
    # runs).  Only on the full load, like catalog_rows.
    not_found: dict[str, Any] | None = None
    if not verdict:
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            nf_rows = conn.execute(
                "SELECT r.row_idx, r.data_json, r.extracted_json, r.query_agent_json "
                "FROM analytics_catalog_rows r WHERE r.run_id=? AND NOT EXISTS ("
                "  SELECT 1 FROM analytics_candidates c WHERE c.run_id=r.run_id AND c.row_idx=r.row_idx) "
                "ORDER BY r.row_idx",
                (run_id,),
            ).fetchall()
        nf_list: list[dict[str, Any]] = []
        for r in nf_rows[:1000]:
            try:
                d = json.loads(r["data_json"] or "{}")
                ext = json.loads(r["extracted_json"] or "{}") or {}
                trace = json.loads(r["query_agent_json"] or "null")
            except (TypeError, ValueError):
                d, ext, trace = {}, {}, None
            agent = ""
            if isinstance(trace, dict) and trace.get("used_agent"):
                agent = "error" if trace.get("error") else "tried"
            nf_list.append({
                "row_idx": r["row_idx"], "upc": d.get("upc") or d.get("upc_original") or "",
                "itemid": d.get("itemid") or "",
                "title": d.get("title") or "", "brand": d.get("brand") or "",
                "search_keyword": ext.get("search_keyword") or "",
                "agent": agent, "agent_error": (trace or {}).get("error") if agent == "error" else "",
            })
        not_found = {"count": len(nf_rows), "rows": nf_list}

    resp: dict[str, Any] = {
        "run": run_d,
        "catalog_rows": catalog_rows,
        "candidates": candidates,
        "ai_verdict_counts": ai_verdict_counts,
        "asin_conflicts": asin_conflicts,
    }
    if not_found is not None:
        resp["not_found"] = not_found
        try:                                   # sub-brands this run learned or used (brand_families.py)
            from services.analytics.brand_families import pairs_for_run
            resp["learned_brands"] = pairs_for_run(run_id)
            from services.analytics.ai_cost import run_costs
            resp["ai_cost"] = run_costs(run_id)
        except Exception:  # noqa: BLE001
            log.exception("Could not list learned sub-brands for run %s", run_id)
            resp["learned_brands"] = []
    if ai_filtered_count is not None:
        resp["ai_filtered_count"] = ai_filtered_count
    if base_suspects_count is not None:
        resp["base_suspects_count"] = base_suspects_count
    return resp


# --------------------------------------------------------------------------- #
# POST /runs — the wizard endpoint
# --------------------------------------------------------------------------- #


def _parse_json_field(raw: str, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


# --------------------------------------------------------------------------- #
# POST /runs/{run_id}/candidates/verdict — manual verdict override
# --------------------------------------------------------------------------- #

_VERDICT_VALUES = {"verified", "review", "not_approved"}


# Run-wide clean-ups in get_run_detail (legacy verdict restore + legacy high-confidence promotion)
# scan every candidate's data_json, so they only run again when the run has changed since they last
# ran in this process: {run_id: fingerprint after the clean-ups}.
_FIXUPS_DONE: dict[int, str] = {}
_VERIFIER_STATS: dict[int, tuple[str, dict]] = {}   # {run_id: (fingerprint, llm_verifier counts)}


def _run_fingerprint(conn: sqlite3.Connection, run_id: int) -> str:
    """Cheap signature of a run's candidates (run.updated_at + index-only counts, no data_json)."""
    run = conn.execute("SELECT updated_at FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
    n, lo, hi = conn.execute(
        "SELECT COUNT(*), MIN(rowid), MAX(rowid) FROM analytics_candidates WHERE run_id=?", (run_id,),
    ).fetchone()
    verdicts = conn.execute(
        "SELECT verdict, COUNT(*) FROM analytics_candidates WHERE run_id=? GROUP BY verdict ORDER BY verdict",
        (run_id,),
    ).fetchall()
    return f"{run[0] if run else ''}|{n}:{lo}:{hi}|" + ",".join(f"{v[0]}={v[1]}" for v in verdicts)


def _recompute_run_counts(conn: sqlite3.Connection, run_id: int) -> dict[str, int]:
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
        if v == "verified":
            verified += n
        elif v == "review":
            review += n
        elif v == "not_approved":
            not_approved += n
    conn.execute(
        "UPDATE analytics_runs SET total_candidates_found=?, "
        "  verified_count=?, review_count=?, not_approved_count=?, "
        "  updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (total, verified, review, not_approved, run_id),
    )
    return {
        "total_candidates_found": total,
        "verified_count": verified,
        "review_count": review,
        "not_approved_count": not_approved,
    }


@router.post("/runs/{run_id}/candidates/verdict")
def update_candidate_verdict(
    run_id: int,
    body: dict = Body(...),
) -> dict[str, Any]:
    """
    Manually override the verdict on one candidate row. The wizard sets
    verdicts automatically from the confidence-score thresholds; this
    endpoint is the UI's "Promote" / "Reject" / "Approve" / "Discard"
    button — the same workflow the Vetting review modal uses.

    Body: {"row_idx": int, "asin": str, "verdict": "verified"|"review"|"not_approved",
           "review_status": str (optional)}
    """
    row_idx = body.get("row_idx")
    asin = body.get("asin")
    verdict = (body.get("verdict") or "").lower().strip()
    review_status = body.get("review_status") or ""

    if row_idx is None or asin is None:
        raise HTTPException(status_code=400, detail="row_idx and asin are required")
    if verdict not in _VERDICT_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"verdict must be one of {sorted(_VERDICT_VALUES)}",
        )

    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row

        # Update the candidate row and also rewrite the embedded verdict
        # inside data_json so CSV exports / UI reloads stay consistent.
        existing = conn.execute(
            "SELECT data_json FROM analytics_candidates "
            "WHERE run_id=? AND row_idx=? AND asin=?",
            (int(run_id), int(row_idx), str(asin)),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Candidate not found")

        try:
            data = json.loads(existing["data_json"] or "{}")
        except (ValueError, TypeError):
            data = {}
        data["verdict"] = verdict
        if review_status:
            data["review_status"] = review_status

        conn.execute(
            "UPDATE analytics_candidates "
            "SET verdict=?, review_status=?, data_json=? "
            "WHERE run_id=? AND row_idx=? AND asin=?",
            (verdict, review_status, json.dumps(data),
             int(run_id), int(row_idx), str(asin)),
        )

        # Look up the UPC for this catalog row so we can persist the pair.
        cat_row = conn.execute(
            "SELECT data_json FROM analytics_catalog_rows "
            "WHERE run_id=? AND row_idx=?",
            (int(run_id), int(row_idx)),
        ).fetchone()
        upc = ""
        if cat_row:
            try:
                upc = json.loads(cat_row["data_json"] or "{}").get("upc") or ""
            except (ValueError, TypeError):
                pass

        counts = _recompute_run_counts(conn, int(run_id))

    # Persist to the global pair manager outside the write lock.
    if upc:
        if verdict == "not_approved":
            failed = list(data.get("scores", {}).keys()) if data.get("scores") else []
            conf_val = data.get("scores", {}).get("confidence_score")
            database.add_to_blacklist(upc, str(asin), conf_val, failed)
        elif verdict == "verified":
            database.save_verified(upc, str(asin), data, review_status)

    return {
        "ok": True,
        "run_id": int(run_id),
        "row_idx": int(row_idx),
        "asin": str(asin),
        "verdict": verdict,
        "review_status": review_status,
        "counts": counts,
    }


_PACK_STATUS_LABEL = {"confirmed": "Set by a person", "sure": "Sure", "probably": "Probably",
                      "not_sure": "Not sure - check"}


def _pack_export_cells(pack: dict | None) -> list[str]:
    """Export columns "Pack status" and "Pack why" (scores["pack"] from services/analytics/pack_multiplier.py).
    Blank for runs scored before 2026-11-24 until they are rescored."""
    if not isinstance(pack, dict) or not pack.get("status"):
        return ["", ""]
    why = str(pack.get("why") or "")
    if pack.get("status") != "confirmed" and (pack.get("title") is not None or pack.get("fields") is not None):
        why += f" (title: {pack.get('title') if pack.get('title') is not None else '-'}, " \
               f"Amazon fields: {pack.get('fields') if pack.get('fields') is not None else '-'})"
    return [_PACK_STATUS_LABEL.get(pack["status"], pack["status"]), why.strip()]


@router.post("/runs/{run_id}/candidates/pack")
def set_candidate_pack(run_id: int, body: dict = Body(...)) -> dict[str, Any]:
    """A person sets the pack multiplier (vendor units per Amazon sale) on one row.

    Body: {"row_idx": int, "asin": str, "multiplier": int >= 1, "confirmed_by": str (optional)}
    Saved per pair in pack_confirmations, so later runs and rescores of the same vendor item + ASIN
    use it too (services/analytics/pack_multiplier.py). Returns the row's new pack info.
    """
    from services.analytics import pack_multiplier

    row_idx, asin = body.get("row_idx"), str(body.get("asin") or "").strip()
    mult = body.get("multiplier")
    if row_idx is None or not asin:
        raise HTTPException(status_code=400, detail="row_idx and asin are required")
    if isinstance(mult, bool) or not isinstance(mult, int) or not 1 <= mult <= 10000:
        raise HTTPException(status_code=400, detail="multiplier must be a whole number from 1 to 10000")

    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        cand = conn.execute(
            "SELECT data_json FROM analytics_candidates WHERE run_id=? AND row_idx=? AND asin=?",
            (int(run_id), int(row_idx), asin),
        ).fetchone()
        cat = conn.execute(
            "SELECT data_json FROM analytics_catalog_rows WHERE run_id=? AND row_idx=?",
            (int(run_id), int(row_idx)),
        ).fetchone()
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found")
    try:
        source = json.loads(cat["data_json"] or "{}") if cat else {}
    except (ValueError, TypeError):
        source = {}

    pack_multiplier.confirm(source, asin, mult, confirmed_by=str(body.get("confirmed_by") or ""),
                            run_id=int(run_id))
    info = pack_multiplier.compute(source, {"asin": asin})

    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT data_json FROM analytics_candidates WHERE run_id=? AND row_idx=? AND asin=?",
            (int(run_id), int(row_idx), asin),
        ).fetchone()
        try:
            data = json.loads(row["data_json"] or "{}") if row else {}
        except (ValueError, TypeError):
            data = {}
        before = (data.get("scores") or {}).get("pack") or {}
        info = {**info, "title": before.get("title"), "fields": before.get("fields"),
                "before": before.get("multiplier"),
                "amazon_units": before.get("amazon_units")}
        data.setdefault("scores", {})["pack"] = info
        conn.execute(
            "UPDATE analytics_candidates SET amz_pack=?, data_json=? WHERE run_id=? AND row_idx=? AND asin=?",
            (mult if mult > 1 else None, json.dumps(data, default=str), int(run_id), int(row_idx), asin),
        )
    return {"ok": True, "row_idx": int(row_idx), "asin": asin, "amz_pack": mult if mult > 1 else None,
            "pack": info}


@router.post("/runs/{run_id}/candidates/bulk_verdict")
def bulk_update_candidate_verdict(
    run_id: int,
    body: dict = Body(...),
) -> dict[str, Any]:
    """
    Apply the same verdict to a list of (row_idx, asin) pairs. This powers
    the "Reject all" / "Approve all" / "Promote all" bulk actions in the
    Approved / Review / Not Approved tabs of the run detail view.

    Body: {"items": [{"row_idx": int, "asin": str}, ...],
           "verdict": "verified"|"review"|"not_approved",
           "review_status": str (optional)}
    """
    items = body.get("items") or []
    verdict = (body.get("verdict") or "").lower().strip()
    review_status = body.get("review_status") or ""

    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="items must be a non-empty list")
    if verdict not in _VERDICT_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"verdict must be one of {sorted(_VERDICT_VALUES)}",
        )

    updated = 0
    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row
        for it in items:
            row_idx = it.get("row_idx")
            asin = it.get("asin")
            if row_idx is None or asin is None:
                continue
            existing = conn.execute(
                "SELECT data_json FROM analytics_candidates "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (int(run_id), int(row_idx), str(asin)),
            ).fetchone()
            if not existing:
                continue
            try:
                data = json.loads(existing["data_json"] or "{}")
            except (ValueError, TypeError):
                data = {}
            data["verdict"] = verdict
            if review_status:
                data["review_status"] = review_status
            conn.execute(
                "UPDATE analytics_candidates "
                "SET verdict=?, review_status=?, data_json=? "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (verdict, review_status, json.dumps(data),
                 int(run_id), int(row_idx), str(asin)),
            )
            updated += 1

        counts = _recompute_run_counts(conn, int(run_id))

    return {
        "ok": True,
        "run_id": int(run_id),
        "updated": updated,
        "verdict": verdict,
        "review_status": review_status,
        "counts": counts,
    }


@router.post("/runs/{run_id}/candidates/bulk_verdict_all")
def bulk_update_candidate_verdict_all(
    run_id: int,
    body: dict = Body(...),
) -> dict[str, Any]:
    """
    Apply a verdict to EVERY candidate currently in a given verdict bucket for the
    run — entirely server-side, so it never depends on which rows the client has
    loaded (the paginated detail view only holds one page per tab). Powers the
    per-tab "Approve/Reject/Promote All" buttons and the "Bulk approve" category
    modal.

    Body: {"from_verdict": "review"|"not_approved"|"verified",
           "to_verdict":   "verified"|"review"|"not_approved",
           "review_status": str (optional, e.g. "Manually Approved")}

    A non-empty review_status marks the change as a manual decision so the run
    detail's auto-promotion/conflict logic leaves it alone afterwards.
    """
    from_verdict = (body.get("from_verdict") or "").lower().strip()
    to_verdict = (body.get("to_verdict") or "").lower().strip()
    review_status = body.get("review_status") or ""
    if from_verdict not in _VERDICT_VALUES or to_verdict not in _VERDICT_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"from_verdict / to_verdict must be one of {sorted(_VERDICT_VALUES)}",
        )

    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row
        # Single bulk UPDATE: flip the verdict column and mirror verdict +
        # review_status into data_json (via json_set) so the stored blob stays
        # consistent with the column the queries read.
        cur = conn.execute(
            "UPDATE analytics_candidates "
            "SET verdict=?, review_status=?, "
            "    data_json=json_set(data_json, '$.verdict', ?, '$.review_status', ?) "
            "WHERE run_id=? AND verdict=?",
            (to_verdict, review_status, to_verdict, review_status,
             int(run_id), from_verdict),
        )
        updated = cur.rowcount
        counts = _recompute_run_counts(conn, int(run_id))

    return {
        "ok": True,
        "run_id": int(run_id),
        "updated": updated,
        "from_verdict": from_verdict,
        "to_verdict": to_verdict,
        "review_status": review_status,
        "counts": counts,
    }


# --------------------------------------------------------------------------- #
# POST /runs/{run_id}/rescore — re-score candidates with a different title col
# --------------------------------------------------------------------------- #


@router.post("/runs/{run_id}/rescore")
def rescore_run(run_id: int, body: dict = Body(...)) -> dict[str, Any]:
    """
    Kick off a background re-score for an existing run using a different title
    column from the original catalog's raw data.

    Body: {"title_col": "Full Product Title"}
      - title_col: column header name from the raw dict stored in
        analytics_catalog_rows.data_json.raw.  Pass "" to use the
        originally-mapped title field.

    Returns immediately; progress is tracked via the run's progress_done/total
    fields (same mechanism as the search pipeline).
    """
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT id FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    title_col  = (body.get("title_col") or "").strip()
    brand_col  = (body.get("brand_col") or "").strip()
    brand_mode = (body.get("brand_mode") or "col").strip()
    max_rank   = int(body.get("max_rank") or 0)
    min_rank   = int(body.get("min_rank") or 0)
    start_rescore(int(run_id), title_col, brand_col, max_rank, min_rank, brand_mode)
    return {"ok": True, "started": True}


# --------------------------------------------------------------------------- #
# POST /runs/{run_id}/control — pause / stop / resume
# --------------------------------------------------------------------------- #

_ACTIVE_STATUSES   = {"Searching", "Pending", "Vetting"}
_PAUSABLE_STATUSES = {"Searching", "Vetting"}
_RESUMABLE_STATUSES = {"Paused", "Stopped"}
_STOPPABLE_STATUSES = _PAUSABLE_STATUSES | _RESUMABLE_STATUSES | {"Pending"}


@router.post("/runs/{run_id}/control")
def control_analytics_run(run_id: int, body: dict = Body(...)) -> dict[str, Any]:
    """
    Body: {"action": "pause" | "stop" | "resume"}

    pause  — signals the running pipeline to pause after its current step.
    stop   — signals the pipeline to stop and mark the run as Stopped.
    resume — restarts a Paused/Stopped run from where it left off.
    """
    action = (body.get("action") or "").lower().strip()
    if action not in ("pause", "stop", "resume"):
        raise HTTPException(status_code=400, detail="action must be pause, stop, or resume")

    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT status FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    status = run["status"] or ""

    if action == "pause":
        if status not in _PAUSABLE_STATUSES:
            raise HTTPException(status_code=400, detail=f"Run is {status} — can only pause a running run")
        request_pause(run_id)
        # Write immediately so the UI reflects it even if the thread hasn't
        # reached its next control-check point yet.
        with database._LOCK, database._connect() as conn:
            conn.execute(
                "UPDATE analytics_runs SET status='Paused', "
                "progress_phase='Paused by user', updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status NOT IN ('Complete', 'Error', 'Stopped')",
                (run_id,),
            )
        return {"ok": True, "action": "pause", "run_id": run_id}

    if action == "stop":
        if status not in _STOPPABLE_STATUSES:
            raise HTTPException(status_code=400, detail=f"Run is {status} — nothing to stop")
        request_stop(run_id)
        # Write Stopped immediately so the UI reflects it even when the
        # background thread has died (e.g. after a server restart).
        with database._LOCK, database._connect() as conn:
            conn.execute(
                "UPDATE analytics_runs SET status='Stopped', "
                "progress_phase='Stopped by user', updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status NOT IN ('Complete', 'Error')",
                (run_id,),
            )
        return {"ok": True, "action": "stop", "run_id": run_id}

    if action == "resume":
        if status not in _RESUMABLE_STATUSES:
            raise HTTPException(status_code=400, detail=f"Run is {status} — can only resume a Paused or Stopped run")
        ok = resume_run(run_id)
        if not ok:
            raise HTTPException(status_code=400, detail="Could not resume run")
        return {"ok": True, "action": "resume", "run_id": run_id}


# --------------------------------------------------------------------------- #
# DELETE /runs/{run_id} — permanently remove a run and all its data
# --------------------------------------------------------------------------- #

@router.delete("/runs/{run_id}")
def delete_analytics_run(run_id: int) -> dict[str, Any]:
    request_stop(run_id)
    with database._LOCK, database._connect() as conn:
        run = conn.execute(
            "SELECT id FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        conn.execute("DELETE FROM analytics_runs WHERE id=?", (run_id,))
    return {"ok": True, "deleted": run_id}


# --------------------------------------------------------------------------- #
# AI check endpoints
# --------------------------------------------------------------------------- #


@router.get("/runs/{run_id}/vision_check/estimate")
def vision_check_estimate(run_id: int) -> dict[str, Any]:
    """Cost / time estimate for the AI image check: approved pairs minus barcode-confirmed ones."""
    est = vision_cost(vision_count(run_id))
    est["already_running"] = vision_running(run_id)
    return est


@router.post("/runs/{run_id}/vision_check")
def start_vision_check_endpoint(run_id: int) -> dict[str, Any]:
    """Start the AI image check of this run's approvals in a background thread."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT id FROM analytics_runs WHERE id=?", (run_id,)).fetchone():
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if vision_running(run_id):
        return {"ok": True, "already_running": True}
    from services.analytics.runner import post_run_ai_running
    if post_run_ai_running(run_id) or ai_check_running(run_id):
        raise HTTPException(status_code=400, detail="Another AI step is running for this run; wait for it to finish")
    start_vision_check(run_id)
    return {"ok": True, "started": True}


@router.post("/runs/{run_id}/vision_check/stop")
def stop_vision_check_endpoint(run_id: int) -> dict[str, Any]:
    """Stop the AI image check (answers found so far are kept)."""
    running = vision_running(run_id)
    stop_vision_check(run_id)
    if not running:        # orphan guard, like ai_check: clear a stale 'Running' after a server restart
        with database._LOCK, database._connect() as conn:
            conn.execute("UPDATE analytics_runs SET image_check_status='Stopped' "
                         "WHERE id=? AND image_check_status='Running'", (run_id,))
    return {"ok": True}


@router.get("/runs/{run_id}/ai_check/estimate")
def ai_check_estimate(run_id: int, verdict: str = "review") -> dict[str, Any]:
    """Return cost/time estimate for running AI check on candidates of this run.

    verdict may be a comma-separated list (e.g. "review,not_approved") or "all"/""
    to count every candidate.
    """
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        verdicts = [v.strip() for v in verdict.split(",") if v.strip() and v.strip() != "all"]
        # count only what a run would actually ASK: already-answered candidates are skipped by
        # the check itself (resume, 2026-12-15), so they must not be priced either
        unanswered = " AND (ai_verdict IS NULL OR ai_verdict='')"
        if verdicts:
            placeholders = ",".join("?" * len(verdicts))
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM analytics_candidates "
                f"WHERE run_id=? AND verdict IN ({placeholders}){unanswered}",
                [run_id] + verdicts,
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM analytics_candidates WHERE run_id=?{unanswered}",
                (run_id,),
            ).fetchone()
    count = row["cnt"] if row else 0
    est   = ai_check_cost(count)
    est["already_running"] = ai_check_running(run_id)
    return est


@router.post("/runs/{run_id}/ai_check")
def start_ai_check_endpoint(run_id: int, body: dict = Body(...)) -> dict[str, Any]:
    """Start AI check for candidates of this run in a background thread.

    body.verdict may be a comma-separated list (e.g. "review,not_approved"),
    "all", or "" to check every candidate.
    """
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT id FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    if ai_check_running(run_id):
        return {"ok": True, "already_running": True}
    from services.analytics.runner import post_run_ai_running
    if post_run_ai_running(run_id):
        raise HTTPException(status_code=400, detail="Another AI step is running for this run; wait for it to finish")

    # Reset the "applied" flag so the Apply button becomes available again after a re-check.
    with database._LOCK, database._connect() as conn:
        conn.execute(
            "UPDATE analytics_runs SET ai_decisions_applied=0, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (run_id,),
        )

    verdict_filter = (body.get("verdict") or "review").lower().strip()
    if verdict_filter == "all":
        verdict_filter = ""
    start_ai_check(run_id, verdict_filter)
    return {"ok": True, "started": True}


@router.post("/runs/{run_id}/ai_check/stop")
def stop_ai_check_endpoint(run_id: int) -> dict[str, Any]:
    """Signal the running AI check to stop immediately.

    If an in-memory thread is alive → set its stop Event (fast path).
    If the server was restarted and the thread is dead but the DB still says
    'Running' (orphan state) → update the DB directly so the UI clears.
    """
    running = ai_check_running(run_id)
    stop_ai_check(run_id)   # sets the Event; harmless if no thread is alive

    # Orphan guard: if no live thread owns this run, forcibly clear the DB status
    # so the UI doesn't show a permanent spinner.
    if not running:
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT ai_check_status FROM analytics_runs WHERE id=?", (run_id,)
            ).fetchone()
        if row and (row["ai_check_status"] or "").startswith("Running"):
            with database._LOCK, database._connect() as conn:
                conn.execute(
                    "UPDATE analytics_runs SET ai_check_status='Stopped' WHERE id=?",
                    (run_id,),
                )
            return {"ok": True, "was_running": False, "orphan_cleared": True}

    return {"ok": True, "was_running": running, "stopping": running}


# ── Eligibility (CAN_SELL/NEEDS_APPROVAL/RESTRICTED) + storage fee ─────────────
@router.get("/runs/{run_id}/eligibility/estimate")
def eligibility_estimate(run_id: int) -> dict[str, Any]:
    """How many DISTINCT Approved/Review ASINs would be checked (= live API calls)."""
    return {
        "unique_asins": approved_review_asins(run_id),
        "already_running": elig_check_running(run_id),
    }


@router.post("/runs/{run_id}/eligibility")
def start_eligibility_endpoint(run_id: int) -> dict[str, Any]:
    """Fetch eligibility + storage fee for this run's Approved/Review ASINs (background)."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT id FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if elig_check_running(run_id):
        return {"ok": True, "already_running": True}
    start_eligibility_check(run_id)
    return {"ok": True, "started": True}


@router.post("/runs/{run_id}/eligibility/stop")
def stop_eligibility_endpoint(run_id: int) -> dict[str, Any]:
    """Signal the running eligibility check to stop; clear an orphaned status."""
    running = elig_check_running(run_id)
    stop_eligibility_check(run_id)
    if not running:
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT elig_check_status FROM analytics_runs WHERE id=?", (run_id,)
            ).fetchone()
        if row and (row["elig_check_status"] or "").startswith("Running"):
            with database._LOCK, database._connect() as conn:
                conn.execute(
                    "UPDATE analytics_runs SET elig_check_status='Stopped' WHERE id=?",
                    (run_id,),
                )
            return {"ok": True, "orphan_cleared": True}
    return {"ok": True, "was_running": running}


# ── Learned sub-brands (Hygea -> PDI ...) ─────────────────────────────────────
@router.get("/ai_cost/month")
def ai_cost_month() -> dict[str, Any]:
    """This calendar month's real AI spend across all runs: {"total": $, "openai": $}."""
    from services.analytics.ai_cost import month_costs
    return month_costs()


@router.get("/upc_info")
def upc_info(upc: str, fetch: int = 0, vendor_title: str = "") -> dict[str, Any]:
    """What the public UPC database says the vendor's barcode names (cache first).
    fetch=1: ask the database now (the row's 'Check now' button).  With vendor_title also
    returns vendor_match: ok / conflict / unknown - a color hint for a person, decides nothing."""
    from services.analytics.upc_lookup import lookup, titles_agree
    info = lookup(upc, allow_network=bool(fetch))
    if vendor_title and info.get("state") == "found":
        info["vendor_match"] = titles_agree(info.get("title") or "", vendor_title)
    return info


@router.get("/ai_cost/report")
def ai_cost_report(date_from: str = "", date_to: str = "") -> dict[str, Any]:
    """The Reports tab's AI-cost dashboard: months, steps, models, days, and every run with
    its cost per item.  date_from / date_to (YYYY-MM-DD) narrow everything but months."""
    from services.analytics.ai_cost import report
    return report(date_from, date_to)


@router.post("/brand_families/add")
def add_brand_family(body: dict = Body(...)) -> dict[str, Any]:
    """Body: {"sub_brand": "JOBST", "parent_brand": "Essity"}.  A pair the person adds by hand;
    re-score a run to apply it there."""
    from services.analytics.brand_families import add_pair_manual
    try:
        return {"ok": True, **add_pair_manual(str(body.get("sub_brand") or ""),
                                              str(body.get("parent_brand") or ""),
                                              str(body.get("note") or ""))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/brand_families/remove")
def remove_brand_family(body: dict = Body(...)) -> dict[str, Any]:
    """Body: {"sub_key": "hygea", "parent_key": "pdi"}.  The pair is never used or learned again;
    re-score a run to apply it there."""
    from services.analytics.brand_families import remove_pair
    sub_key = str(body.get("sub_key") or "").strip()
    parent_key = str(body.get("parent_key") or "").strip()
    if not sub_key or not parent_key:
        raise HTTPException(status_code=400, detail="sub_key and parent_key are required")
    if not remove_pair(sub_key, parent_key):
        raise HTTPException(status_code=404, detail="No such learned sub-brand")
    return {"ok": True}


# ── Post-run AI actions: LLM query fallback / LLM approval verifier ───────────
# Used to be wizard options that ran inside the search; now buttons on a Complete run.

@router.get("/runs/{run_id}/post_ai/estimate")
def post_ai_estimate(run_id: int, include_tried: bool = False) -> dict[str, Any]:
    """Rows / approvals each step would send and the estimated cost."""
    with database._connect() as conn:
        if not conn.execute("SELECT id FROM analytics_runs WHERE id=?", (run_id,)).fetchone():
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return post_run_ai_estimate(run_id, include_tried=bool(include_tried))


@router.post("/runs/{run_id}/post_ai")
def start_post_ai(run_id: int, body: dict = Body(...)) -> dict[str, Any]:
    """Body: {"step": "fallback" | "verifier", "include_tried": false}"""
    step = str(body.get("step") or "").strip().lower()
    ok, reason = start_post_run_ai(run_id, step, include_tried=bool(body.get("include_tried")))
    if not ok:
        raise HTTPException(status_code=400, detail=reason)
    return {"ok": True, "started": True, "step": step}


@router.post("/runs/{run_id}/post_ai/stop")
def stop_post_ai(run_id: int) -> dict[str, Any]:
    """Stop the running post-run AI step after its current row / approval."""
    return {"ok": True, "was_running": stop_post_run_ai(run_id)}


@router.post("/runs/{run_id}/ai_check/apply")
def apply_ai_decisions(run_id: int) -> dict[str, Any]:
    """Apply AI verdicts to candidate verdicts.

    ai_verdict='approve' → verdict='verified'
    ai_verdict='reject'  → verdict='not_approved'
    ai_verdict='uncertain' — left unchanged.
    Returns {approved: N, rejected: N, counts: {...}}.
    """
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT id FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    approved = rejected = 0
    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row

        # Approve: ai_verdict='approve' → verdict='verified'
        # Set review_status='ai-accepted' so the ASIN-conflict cap and auto-promotion
        # guards (both check for non-empty review_status) never override this decision.
        rows_approve = conn.execute(
            "SELECT row_idx, asin, data_json FROM analytics_candidates "
            "WHERE run_id=? AND ai_verdict='approve'",
            (run_id,),
        ).fetchall()
        for r in rows_approve:
            try:
                data = json.loads(r["data_json"] or "{}")
            except (ValueError, TypeError):
                data = {}
            data["verdict"] = "verified"
            conn.execute(
                "UPDATE analytics_candidates "
                "SET verdict='verified', review_status='ai-accepted', data_json=? "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (json.dumps(data), run_id, r["row_idx"], r["asin"]),
            )
            approved += 1

        # Reject: ai_verdict='reject' → verdict='not_approved'
        # Set review_status='ai-rejected' so auto-promotion never reverses this decision.
        rows_reject = conn.execute(
            "SELECT row_idx, asin, data_json FROM analytics_candidates "
            "WHERE run_id=? AND ai_verdict='reject'",
            (run_id,),
        ).fetchall()
        for r in rows_reject:
            try:
                data = json.loads(r["data_json"] or "{}")
            except (ValueError, TypeError):
                data = {}
            data["verdict"] = "not_approved"
            conn.execute(
                "UPDATE analytics_candidates "
                "SET verdict='not_approved', review_status='ai-rejected', data_json=? "
                "WHERE run_id=? AND row_idx=? AND asin=?",
                (json.dumps(data), run_id, r["row_idx"], r["asin"]),
            )
            rejected += 1

        counts = _recompute_run_counts(conn, run_id)
        conn.execute(
            "UPDATE analytics_runs SET ai_decisions_applied=1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (run_id,),
        )

    return {"ok": True, "approved": approved, "rejected": rejected, "counts": counts}

def _timing_calibration(pages_cap: int) -> dict[str, tuple[float, int]]:
    """{stage: (median seconds per input unit, sample count)} from finished runs.
    Only stages with >= 3 samples are returned; empty before any history exists."""
    try:
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT tier, units, seconds, pages_cap FROM analytics_run_timing "
                "WHERE units > 0 AND seconds > 0 ORDER BY id DESC LIMIT 300"
            ).fetchall()
    except sqlite3.OperationalError:      # table doesn't exist until the first logged run
        return {}
    per: dict[str, list[float]] = {}
    for r in rows:
        if r["tier"] in ("itemid", "title") and int(r["pages_cap"] or 0) != pages_cap:
            continue
        per.setdefault(r["tier"], []).append(r["seconds"] / r["units"])
    return {t: (median(v), len(v)) for t, v in per.items() if len(v) >= 3}


@router.post("/estimate")
async def estimate_run(
    catalog_file: UploadFile = File(...),
    header_row: int = Form(...),
    mapping: str = Form(...),
    brand: str = Form(""),
    search_methods: str = Form(...),
    pages_per_title: int = Form(3),
    sheet_name: str = Form(""),
    use_query_agent: bool = Form(False),
    use_llm_verifier: bool = Form(False),
    ai_clean_titles: bool = Form(False),
) -> dict[str, Any]:
    """Count-based estimate of everything between 'Start run' and scored results.
    No SP-API calls and no DB writes."""
    try:
        data = await read_upload_limited(catalog_file)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read upload: {exc}")
 
    try:
        mapping_dict = json.loads(mapping)
        methods = set(json.loads(search_methods))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Bad mapping / search_methods JSON")
    if not isinstance(mapping_dict, dict):
        raise HTTPException(status_code=400, detail="mapping must be a JSON object")
 
    try:
        sniff_file(catalog_file.filename or "", data)
        rows = parse_source_rows(
            filename=catalog_file.filename or "catalog.xlsx", data=data,
            header_row_idx=int(header_row), mapping=mapping_dict,
            brand=brand or "", sheet_name=sheet_name or "",
        )
        rows, _report = validate_catalog(rows)   # same cleaning as the real run
    except CatalogRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Estimate: could not parse %s", catalog_file.filename)
        raise HTTPException(
            status_code=400,
            detail=describe_parse_error(exc, catalog_file.filename or ""),
        )
 
    unlimited = pages_per_title <= 0
    cap = min(3 if unlimited else pages_per_title, MAX_TITLE_PAGES)
    pages_by_scen = (1, min(2, cap), cap)
    n_rows = len(rows)
 
    upcs: set[str] = set()
    for r in rows:
        u = (r.upc or "").strip()
        if len(u) == 11 and u.isdigit():
            u = "0" + u
        if u:
            upcs.add(u)
    u12 = sum(1 for u in upcs if u.isdigit() and len(u) == 12)
    e13 = sum(1 for u in upcs if u.isdigit() and len(u) == 13)
    ids = {(r.itemid or "").strip() for r in rows if (r.itemid or "").strip()}
    terms = {t for t in (_clean_search_query(r.search_term) for r in rows if r.search_term) if t}
 
    # best identifier per row decides how many rows will reach the LLM agent
    n_upc_rows = sum(1 for r in rows if (r.upc or "").strip())
    n_id_rows = sum(1 for r in rows
                    if not (r.upc or "").strip() and (r.itemid or "").strip())
    class_rows = {"upc": n_upc_rows, "id": n_id_rows,
                  "none": n_rows - n_upc_rows - n_id_rows}
 
    def agent_estimate(i: int) -> tuple[int, float, float]:
        """(rows reaching the agent, seconds, dollars) for scenario i."""
        n = secs = usd = 0.0
        for k, cnt in class_rows.items():
            a = cnt * EST_AGENT_RATE[k][i]
            n += a
            secs += a * EST_AGENT_SEC[k]
            usd += a * EST_AGENT_COST_ROW[i]
        return round(n), secs, usd
 
    cal = _timing_calibration(max(0, pages_per_title))
 
    def build(i: int) -> list[dict]:
        spc, pg = EST_SEC_PER_CALL[i], pages_by_scen[i]
        out: list[dict] = []
 
        def add(key: str, label: str, work: str, units: int, model_secs: float) -> None:
            if key in cal:      # measured seconds-per-unit beats the built-in guess
                secs, meas = units * cal[key][0] * CAL_SPREAD[i], True
            else:
                secs, meas = model_secs, False
            out.append({"key": key, "label": label, "work": work,
                        "seconds": secs, "measured": meas})
 
        if ai_clean_titles:
            add("clean", "AI title cleaning", f"{n_rows:,} titles",
                n_rows, n_rows * EST_CLEAN_SEC_ROW)
        if "UPC" in methods:
            misses = round(len(upcs) * EST_UPC_MISS_RATE[i])
            calls = 2 * -(-u12 // 20) + -(-e13 // 20) + misses
            add("upc", "UPC lookup", f"{len(upcs):,} UPCs · ~{calls:,} calls",
                len(upcs), calls * spc + misses * EST_PAGE_SLEEP)
        if "ItemID" in methods:
            calls = len(ids) * pg
            add("itemid", "Item ID search", f"{len(ids):,} item IDs · ~{calls:,} calls",
                len(ids), calls * spc + len(ids) * (pg - 1) * EST_PAGE_SLEEP)
        if "Title" in methods:
            calls = len(terms) * pg
            add("title", "Title search", f"{len(terms):,} titles · ~{calls:,} calls",
                len(terms), calls * spc + len(terms) * (pg - 1) * EST_PAGE_SLEEP)
        if use_query_agent:
            n, secs, _ = agent_estimate(i)
            add("agent", "LLM query fallback", f"~{n:,} rows with no candidates",
                n, secs)
        if use_llm_verifier:
            n = round(n_rows * EST_APPROVE_RATE[i])
            add("verifier", "LLM approval check", f"~{n:,} approvals audited",
                n, n * EST_VERIFIER_SEC)
        # Measured search stages already include their own scoring time.
        if not any(k in cal for k in ("upc", "itemid", "title")):
            add("scoring", "Scoring & saving", f"{n_rows:,} rows",
                n_rows, n_rows * EST_SCORING_SEC_ROW[i])
        return out
 
    scen = [build(0), build(1), build(2)]
    stages = [{
        "key": m["key"], "label": m["label"], "work": m["work"], "measured": m["measured"],
        "low": round(scen[0][k]["seconds"]), "mid": round(m["seconds"]),
        "high": round(scen[2][k]["seconds"]),
    } for k, m in enumerate(scen[1])]
    total = {k: sum(s[k] for s in stages) for k in ("low", "mid", "high")}
 
    def cost(i: int) -> float:
        c = 0.0
        if use_query_agent:
            c += agent_estimate(i)[2]
        if use_llm_verifier:
            c += round(n_rows * EST_APPROVE_RATE[i]) * (500 * 3 + 60 * 15) / 1_000_000
        return round(c, 4)
 
    return {
        "rows": n_rows,
        "stages": stages,
        "total": total,
        "cost": {"mid": cost(1), "high": cost(2)},
        "pages_assumed": cap,
        "unlimited_unmeasured": unlimited and any(
            (not s["measured"]) and s["key"] in ("itemid", "title") for s in stages),
        "calibrated_runs": max((v[1] for v in cal.values()), default=0),
    }
 

# --------------------------------------------------------------------------- #
# GET /runs/{run_id}/export — multi-sheet Excel download
# --------------------------------------------------------------------------- #

_HDR_FONT = Font(bold=True)


@router.get("/runs/{run_id}/brands")
def get_run_brands(run_id: int) -> dict[str, Any]:
    """Distinct Amazon brand values present among this run's candidates, with
    counts, for the "Remove Brands" picker. NULL/blank -> '(Blanks)'."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT id FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        rows = conn.execute(
            f"""
            SELECT COALESCE(NULLIF({_AMZ_BRAND_EXPR}, ''), '(Blanks)') AS brand,
                   COUNT(*) AS count
            FROM analytics_candidates
            WHERE run_id=?
            GROUP BY brand
            ORDER BY count DESC
            """,
            (run_id,),
        ).fetchall()
    return {"brands": [dict(r) for r in rows]}


class FilterBrandsBody(BaseModel):
    remove_brands: list[str]


@router.post("/runs/{run_id}/filter-brands")
def filter_run_brands(run_id: int, body: FilterBrandsBody) -> dict[str, Any]:
    """Permanently delete candidates whose Amazon brand is in remove_brands.
    '(Blanks)' removes both NULL and empty-string brand rows."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute("SELECT id FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    if not body.remove_brands:
        return {"deleted": 0, "remaining": 0}

    remove_set = [b for b in body.remove_brands if b != "(Blanks)"]
    remove_blank = "(Blanks)" in body.remove_brands

    with database._LOCK, database._connect() as conn:
        conn.row_factory = sqlite3.Row
        deleted = 0
        if remove_set:
            placeholders = ",".join("?" * len(remove_set))
            cur = conn.execute(
                f"DELETE FROM analytics_candidates WHERE run_id=? AND {_AMZ_BRAND_EXPR} IN ({placeholders})",
                [run_id] + remove_set,
            )
            deleted += cur.rowcount
        if remove_blank:
            cur = conn.execute(
                f"DELETE FROM analytics_candidates WHERE run_id=? "
                f"AND ({_AMZ_BRAND_EXPR} IS NULL OR {_AMZ_BRAND_EXPR} = '')",
                (run_id,),
            )
            deleted += cur.rowcount

        # Keep the run's cached tab-badge counts (Approved/Review/Not Approved)
        # in sync — the same guard every other bulk candidate mutation in this
        # file already applies (_recompute_run_counts).
        counts = _recompute_run_counts(conn, run_id)
        remaining_row = conn.execute(
            "SELECT COUNT(*) AS n FROM analytics_candidates WHERE run_id=?", (run_id,)
        ).fetchone()
        remaining = remaining_row["n"] if remaining_row else 0

    return {"deleted": deleted, "remaining": remaining, "counts": counts}


# --------------------------------------------------------------------------- #
# GET /runs/{run_id}/export — multi-sheet Excel download
# --------------------------------------------------------------------------- #

_HDR_FONT = Font(bold=True)


_APPROVED_FILL = PatternFill("solid", start_color="C6EFCE", end_color="C6EFCE")


def _green_cell(ws, value) -> WriteOnlyCell:
    c = WriteOnlyCell(ws, value=value)
    c.fill = _APPROVED_FILL
    return c


def _hdr_row(ws, titles: list[str]) -> list[WriteOnlyCell]:
    cells = []
    for t in titles:
        c = WriteOnlyCell(ws, value=t)
        c.font = _HDR_FONT
        cells.append(c)
    return cells


@router.get("/runs/{run_id}/export")
def export_analytics_run(
    run_id: int,
    min_rank: int = 0,
    max_rank: int = 0,
    skip_null_rank: bool = False,
    skip_rejected: bool = False,
    sheets: str = "",
):
    """
    Return a four-sheet Excel workbook filtered by the caller's rank window:
      Sheet 1 "Approved"     — verified candidates
      Sheet 2 "Review"       — review candidates
      Sheet 3 "Not Approved" — not_approved candidates
      Sheet 4 "Not Found"    — catalog rows with no Amazon match
    """
    # sheets: the caller picks the piles ("approved,review,not_found"); empty = everything.
    # skip_rejected stays as the old spelling of "everything but Not Approved".
    _sheet_map = {"approved": "verified", "verified": "verified", "review": "review",
                  "not_approved": "not_approved", "rejected": "not_approved", "not_found": "not_found"}
    wanted = ({_sheet_map[s.strip().lower()] for s in sheets.split(",") if s.strip().lower() in _sheet_map}
              if sheets.strip() else {"verified", "review", "not_approved", "not_found"})
    if skip_rejected:
        wanted.discard("not_approved")
    if not wanted:
        raise HTTPException(status_code=400, detail="sheets selected nothing to export")
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        run = conn.execute(
            "SELECT * FROM analytics_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        run_d = dict(run)
 
        # Use json_extract so we never load the full data_json blob into Python
        # for large runs (74k candidates × 3 KB = ~220 MB → OOM crash).
        # Extract only the fields needed by the workbook, including scorer details.
        cat_rows = conn.execute(
            """
            SELECT row_idx,
                   COALESCE(NULLIF(json_extract(data_json, '$.upc'), ''),
                            json_extract(data_json, '$.upc_original')) AS upc,  -- rejected UPCs still shown
                   json_extract(data_json, '$.itemid') AS itemid,
                   json_extract(data_json, '$.title')  AS title,
                   json_extract(data_json, '$.brand')  AS brand,
                   json_extract(data_json, '$.raw')    AS raw_json,
                   extracted_json
            FROM analytics_catalog_rows
            WHERE run_id=? ORDER BY row_idx
            """,
            (run_id,),
        ).fetchall()
 
        # Apply the run's permanent rank exclusion so BSR-filtered items are also
        # absent from the export (same logic as get_run_detail).
        _exp_run_max = int(run_d.get("max_rank") or 0)
        _exp_run_min = int(run_d.get("min_rank") or 0)
        _exp_rank_clause = ""
        if _exp_run_max > 0:
            _exp_rank_clause += f" AND (sales_rank IS NULL OR sales_rank <= {_exp_run_max})"
        if _exp_run_min > 0:
            _exp_rank_clause += f" AND sales_rank IS NOT NULL AND sales_rank >= {_exp_run_min}"
 
        _cand_wanted = sorted(wanted & {"verified", "review", "not_approved"})
        _wanted_clause = ("AND verdict IN (" + ",".join(f"'{v}'" for v in _cand_wanted) + ")"
                          if len(_cand_wanted) < 3 else "")
        cand_rows = conn.execute(
            f"""
            SELECT row_idx, asin, confidence, verdict, sales_rank, amz_pack,
                   eligibility_status, storage_fee, storage_fee_peak,
                   image_verdict, image_reason,
                   COALESCE(
                       json_extract(data_json, '$.amazon.title'), ''
                   ) AS amz_title,
                   COALESCE(
                       json_extract(data_json, '$.amazon.matching_title'), ''
                   ) AS cleaned_amz_title,
                   COALESCE(
                       json_extract(data_json, '$.amazon.brand'),
                       json_extract(data_json, '$.amazon.manufacturer'),
                       ''
                   ) AS amz_brand,
                   json_extract(data_json, '$.scores') AS scores_json
            FROM analytics_candidates
            WHERE run_id=? {_exp_rank_clause}
                  {_wanted_clause}
            ORDER BY confidence DESC
            """,
            (run_id,),
        ).fetchall()
 
    # Parse passthrough column list from the run metadata.
    pt_cols: list[str] = []
    try:
        pt_raw = run_d.get("passthrough_cols") or ""
        if pt_raw:
            parsed = json.loads(pt_raw)
            if isinstance(parsed, list):
                pt_cols = [str(c) for c in parsed if c]
    except (ValueError, TypeError):
        pass
 
    src_by_idx: dict[int, dict] = {}
    for r in cat_rows:
        d = dict(r)
        # Parse the raw dict once so passthrough lookups are O(1).
        try:
            d["_raw"] = json.loads(d.get("raw_json") or "{}") if pt_cols else {}
        except (ValueError, TypeError):
            d["_raw"] = {}
        try:
            d["_extracted"] = json.loads(d.get("extracted_json") or "{}")
        except (ValueError, TypeError):
            d["_extracted"] = {}
        src_by_idx[r["row_idx"]] = d
 
    found_idxs = {c["row_idx"] for c in cand_rows}
 
    def _rank_passes(sales_rank) -> bool:
        if sales_rank is None:
            return not skip_null_rank
        r = int(sales_rank)
        if min_rank > 0 and r < min_rank:
            return False
        if max_rank > 0 and r > max_rank:
            return False
        return True
 
    keyword_cols = ["Search Keyword", "Search Keyword + Spec"] if run_d.get("ai_clean_titles") else []
    cand_hdr = [
        "Row", "Source UPC", "Source Item ID", "Source Title", "Source Brand",
    ] + keyword_cols + [
        "ASIN", "Amazon Title",
    ] + (["Amazon Item Name"] if run_d.get("clean_amazon_titles") else []) + [
        "Amazon Brand", "Units in listing", "Vendor units per sale (AMZ Pack)", "Pack status", "Pack why",
        "BSR", "Confidence", "Scorer verdict",
        "Image check", "Image check reason",
        "Approval Status", "Storage Fee/unit/mo", "Storage Fee/unit/mo (Q4 peak)",
    ] + pt_cols  # Scorer / Scoring explanation / family columns removed at the user's request (2026-11-25)
 
    buckets: dict[str, list] = {"verified": [], "review": [], "not_approved": []}
    for c in cand_rows:
        if not _rank_passes(c["sales_rank"]):
            continue
        src = src_by_idx.get(c["row_idx"], {})
        raw = src.get("_raw") or {}
        pt_values = [raw.get(col, "") for col in pt_cols]
        try:
            score_data = json.loads(c["scores_json"] or "{}")
        except (ValueError, TypeError):
            score_data = {}
        row = safe_spreadsheet_row([
            (c["row_idx"] or 0) + 1,
            src.get("upc") or "",
            src.get("itemid") or "",
            src.get("title") or "",
            src.get("brand") or "",
        ] + ([
            (src.get("_extracted") or {}).get("search_keyword") or "",
            (src.get("_extracted") or {}).get("keyword_specs") or "",
        ] if run_d.get("ai_clean_titles") else []) + [
            c["asin"] or "",
            c["amz_title"] or "",
        ] + ([c["cleaned_amz_title"] or ""] if run_d.get("clean_amazon_titles") else []) + [
            c["amz_brand"] or "",
            (score_data.get("pack") or {}).get("amazon_units") or "",   # pieces in the Amazon listing ("5 ct" -> 5)
            c["amz_pack"] if c["amz_pack"] else 1,   # no pack detected → 1 (single unit)
            *_pack_export_cells(score_data.get("pack")),
            c["sales_rank"] if c["sales_rank"] is not None else "",
            round(float(c["confidence"] or 0), 1),
            score_data.get("scoring_verdict") or "",
            c["image_verdict"] or "",                # blank until the AI image check is run
            c["image_reason"] or "",
            c["eligibility_status"] or "",           # blank until the eligibility check is run
            c["storage_fee"] if c["storage_fee"] is not None else "",
            c["storage_fee_peak"] if c["storage_fee_peak"] is not None else "",
        ] + pt_values)
        buckets.get((c["verdict"] or "").lower(), buckets["not_approved"]).append(row)
 
    wb = Workbook(write_only=True)
 
    # skip_rejected: a run with 137k rejected rows made the workbook too big to download
    # (2026-12-15); the big pile is left out of BOTH the query above and the sheets below.
    for sheet_name, verdict_key in [
        ("Approved", "verified"),
        ("Review", "review"),
        ("Not Approved", "not_approved"),
    ]:
        if verdict_key not in wanted:
            continue
        ws = wb.create_sheet(sheet_name)
        ws.append(_hdr_row(ws, cand_hdr))
        for row in buckets[verdict_key]:
            row = safe_spreadsheet_row(row)
            if verdict_key == "verified":                # Approved rows always light green (user request)
                row = [_green_cell(ws, v) for v in row]
            ws.append(row)
 
    # Not Found sheet — unaffected by rank filter
    if "not_found" not in wanted:
        found_idxs = set(src_by_idx)      # pretend everything was found: the loop below writes nothing
    ws_nf = wb.create_sheet("Not Found") if "not_found" in wanted else None
    if ws_nf is not None:
        ws_nf.append(_hdr_row(ws_nf, [
            "Row", "Source UPC", "Source Item ID", "Source Title", "Source Brand",
        ] + keyword_cols + pt_cols))
    for idx in sorted(src_by_idx.keys()):
        if ws_nf is None or idx in found_idxs:
            continue
        src = src_by_idx[idx]
        raw = src.get("_raw") or {}
        pt_values = [raw.get(col, "") for col in pt_cols]
        ws_nf.append(safe_spreadsheet_row([
            idx + 1,
            src.get("upc") or "",
            src.get("itemid") or "",
            src.get("title") or "",
            src.get("brand") or "",
        ] + ([
            (src.get("_extracted") or {}).get("search_keyword") or "",
            (src.get("_extracted") or {}).get("keyword_specs") or "",
        ] if run_d.get("ai_clean_titles") else []) + pt_values))
 
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
 
    # Strip non-ASCII characters so Content-Disposition filename is always valid.
    # Non-ASCII chars (e.g. Cyrillic) in unencoded filenames confuse browsers and
    # can cause the response to be saved as "export.txt" instead of the xlsx file.
    raw_name = str(run_d.get("name") or f"run-{run_id}").replace(" ", "_")
    ascii_name = "".join(
        c if c.isascii() and (c.isalnum() or c in "._-") else "_"
        for c in raw_name
    )
    safe_name = ascii_name.strip("_")[:120] or f"run-{run_id}"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}_analytics.xlsx"'},
    )
 


# --------------------------------------------------------------------------- #
# Quick Search — transient single-item ASIN search, no DB writes
# --------------------------------------------------------------------------- #

@router.post("/runs")
async def create_analytics_run(
    catalog_file: UploadFile = File(...),
    name: str = Form(...),
    marketplace: str = Form("US"),
    header_row: int = Form(...),
    mapping: str = Form(...),           # JSON-encoded {"upc": "3", ...}
    brand: str = Form(""),
    search_methods: str = Form(...),    # JSON-encoded list
    pages_per_title: int = Form(5),
    ai_clean_titles: bool = Form(False),
    max_rank: int = Form(0),
    min_rank: int = Form(0),
    vetting_mode: str = Form("cpg"),
    scoring_method: str = Form("weighted"),
    use_query_agent: bool = Form(False),
    use_llm_verifier: bool = Form(False),
    use_ai_reader: bool = Form(False),           # AI title reader (abbreviations), Claude
    clean_amazon_titles: bool = Form(False),
    sheet_name: str = Form(""),
    passthrough_cols: str = Form(""),   # JSON array of vendor column header names to carry into export
) -> dict[str, Any]:
    """
    Create a new Analytics run.
 
    The wizard sends us a multipart POST with the raw catalog file plus
    every decision the user made in steps 1-4. We check the file, parse it with
    their chosen header row + column mapping, persist the resulting
    source rows, and kick off a background thread that runs the
    3-tier SP-API search + vetting.
 
    Response shape:
        {"run_id": 17, "total_catalog_items": 142, "status": "Searching",
         "warnings": [...], "warning_summary": "..."}
    """
    try:
        data = await read_upload_limited(catalog_file)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read upload: {exc}")
 
    mapping_dict = _parse_json_field(mapping, {})
    methods_list = _parse_json_field(search_methods, [])
    if not isinstance(mapping_dict, dict):
        raise HTTPException(status_code=400, detail="mapping must be a JSON object")
    if not isinstance(methods_list, list) or not methods_list:
        raise HTTPException(status_code=400, detail="search_methods must be a non-empty JSON array")
    if "Title" not in methods_list:
        ai_clean_titles = False      # the AI title reader only feeds Title search (user rule 2026-11-30)
    scoring_method = scoring_method.strip().lower()
    if scoring_method not in SCORING_METHODS:
        raise HTTPException(
            status_code=400,
            detail="scoring_method must be one of: weighted, cascade, classifier, old",
        )
    if (use_query_agent or use_llm_verifier or use_ai_reader or clean_amazon_titles) and not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(
            status_code=400,
            detail="Set ANTHROPIC_API_KEY in .env to use the LLM query fallback, the LLM verifier, "
                   "the AI title reader, or Amazon title cleanup",
        )
    if ai_clean_titles and not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("OPENAI_API_KEY")):
        raise HTTPException(
            status_code=400,
            detail="Set ANTHROPIC_API_KEY or OPENAI_API_KEY in .env to use \"AI reads vendor titles\"",
        )
 
    # Check the file, parse it with the wizard's picks, clean the UPC column.
    try:
        sniff_file(catalog_file.filename or "", data)
        rows = parse_source_rows(
            filename=catalog_file.filename or "catalog.xlsx",
            data=data,
            header_row_idx=int(header_row),
            mapping=mapping_dict,
            brand=brand or "",
            sheet_name=sheet_name or "",
        )
        rows, report = validate_catalog(rows)
    except CatalogRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Could not parse %s", catalog_file.filename)
        raise HTTPException(
            status_code=400,
            detail=describe_parse_error(exc, catalog_file.filename or ""),
        )
 
    if not rows:
        raise HTTPException(
            status_code=400,
            detail="No catalog rows found after applying your column mapping. "
                   "Check the header row and UPC / Item ID / Title columns.",
        )
    if methods_list == ["UPC"] and not any((r.upc or "").strip() for r in rows):
        raise HTTPException(
            status_code=400,
            detail="Only \"Search by UPC\" is picked, but none of the rows has a usable UPC in the "
                   "column mapped as UPC, so nothing would be searched. Check the UPC column in step 3 "
                   "(or add Item ID / Title search).",
        )
 
    # ── Deduplicate catalog rows ─────────────────────────────────────────────
    # Vendor catalogs frequently repeat the same SKU on multiple lines.  A row is
    # treated as a duplicate only when it repeats a STRONG identity, keeping the
    # FIRST occurrence (its original row_idx is preserved so UI row numbers stay
    # meaningful).
    #
    # Key priority: UPC (the globally-unique per-product identifier) is preferred;
    # when an Item ID is also present, BOTH must match.  This is deliberate — some
    # vendor files leave the real "Item #" column blank and the wizard's Item ID
    # ends up mapped to a low-cardinality column (Manufacturer, Category).  Keying
    # on Item ID alone then collapses thousands of distinct products onto one row
    # per manufacturer.  Requiring the UPC (or UPC+ItemID together) prevents that,
    # while also never merging two genuinely different SKUs that share a case UPC.
    # Only when there is NO UPC do we fall back to Item ID — and even then we pair
    # it with the title so a low-cardinality Item ID can't collapse the file.
    # Same UPC but a different SIZE in the title is a different product (Biofreeze reuses one UPC for its
    # 3 oz and 2.5 oz roll-ons; the 2.5 oz line was merged away and never searched, 2026-12-08). Lines
    # that differ only in case pack ("144 (12x12)/3 oz." vs "24 (8x3)/3 oz.") still merge.
    _SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(fl\.?\s*oz|oz|ml|l|g|kg|lbs?|ct|count)\b", re.I)

    def _size_sig(title):
        return tuple(sorted({f"{float(n):g}{re.sub(r'[^a-z]', '', u.lower())}" for n, u in _SIZE_RE.findall(title or "")}))

    def _dedup_key(r):
        norm_upc   = r.upc.strip()
        norm_id    = r.itemid.strip().upper().replace("-", "").replace(" ", "")
        norm_title = r.title.strip().lower()
        if norm_upc and norm_id:
            return ("upc+id", norm_upc, norm_id, _size_sig(r.title))
        if norm_upc:
            return ("upc", norm_upc, _size_sig(r.title))
        if norm_id and norm_title:
            return ("id+title", norm_id, norm_title)
        if norm_id:
            return ("id", norm_id)
        return ("title", norm_title)
 
    seen_keys: set = set()
    deduped = []
    for row in rows:
        k = _dedup_key(row)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        deduped.append(row)
 
    duplicates_removed = len(rows) - len(deduped)
    rows = deduped
 
    # Determine brand column/mode for storage so the rescore modal can pre-populate.
    # When brand text is non-empty the wizard was in text mode; otherwise the brand
    # column name comes from mapping["brand"].
    saved_brand_col  = brand.strip() if brand.strip() else (mapping_dict.get("brand") or "")
    saved_brand_mode = "text" if brand.strip() else "col"
 
    # 0 = unlimited (walk every page Amazon returns); the runner bounds it with a
    # safety cap. Positive values are capped at MAX_TITLE_PAGES.
    pages_per_title = clamp_int(pages_per_title, 0, MAX_TITLE_PAGES, 5)
 
    # Validate passthrough_cols — must be a JSON array of strings if provided.
    pt_cols_raw = (passthrough_cols or "").strip()
    pt_cols_validated: list[str] = []
    if pt_cols_raw:
        try:
            parsed_pt = json.loads(pt_cols_raw)
            if isinstance(parsed_pt, list):
                pt_cols_validated = [str(c) for c in parsed_pt if c]
        except (ValueError, TypeError):
            pass  # ignore malformed input — passthrough is optional
 
    run_id = start_analytics_run(
        name=name.strip() or (catalog_file.filename or "Untitled run"),
        marketplace=marketplace or "US",
        search_methods=[str(m) for m in methods_list],
        pages_per_title=pages_per_title,
        ai_clean_titles=bool(ai_clean_titles),
        source_rows=rows,
        max_rank=int(max_rank),
        min_rank=int(min_rank),
        mode=vetting_mode if vetting_mode in ("cpg", "medical") else "cpg",
        scoring_method=scoring_method,
        use_query_agent=bool(use_query_agent),
        use_llm_verifier=bool(use_llm_verifier),
        use_ai_reader=bool(use_ai_reader),
        clean_amazon_titles=bool(clean_amazon_titles),
        brand_col=saved_brand_col,
        brand_mode=saved_brand_mode,
        passthrough_cols=json.dumps(pt_cols_validated) if pt_cols_validated else "",
    )
 
    # Persist the duplicate count so the run detail banner can show it.
    if duplicates_removed > 0:
        with database._LOCK, database._connect() as conn:
            conn.execute(
                "UPDATE analytics_runs SET duplicate_rows_removed=? WHERE id=?",
                (duplicates_removed, run_id),
            )
 
    return {
        "run_id": run_id,
        "total_catalog_items": len(rows),
        "duplicate_rows_removed": duplicates_removed,
        "status": "Searching" if sp_api_configured() else "Error",
        "sp_api_configured": sp_api_configured(),
        "warnings": report.as_dict()["issues"],
        "warning_summary": report.summary(),
    }


@router.post("/quick-search")
def analytics_quick_search(body: dict = Body(...)) -> dict[str, Any]:
    """
    Synchronous single-item ASIN search with full confidence scoring.
    No DB writes — results are returned directly and not persisted.

    Body fields (all optional, at least one required):
      upc:          UPC / EAN barcode string
      itemid:       Item ID / MPN / SKU
      title:        Product title for keyword search
      brand:        Brand name applied to every candidate during scoring
      vetting_mode: "cpg" | "medical"  (default "cpg")
      scoring_method: "weighted" | "cascade" | "classifier" | "old"  (default "weighted"; the same matcher as a run)
      max_rank:     int — BSR cap  (0 = disabled)
      min_rank:     int — BSR floor (0 = disabled)
    """
    if not sp_api_configured():
        raise HTTPException(status_code=503, detail="SP-API credentials not configured")

    upc      = str(body.get("upc")    or "").strip()
    itemid   = str(body.get("itemid") or "").strip()
    title    = str(body.get("title")  or "").strip()
    brand    = str(body.get("brand")  or "").strip()
    mode     = str(body.get("vetting_mode") or "cpg").lower()
    scoring_method = str(body.get("scoring_method") or "weighted").strip().lower()
    if scoring_method not in SCORING_METHODS:
        raise HTTPException(status_code=400, detail="scoring_method must be one of: weighted, cascade, classifier, old")
    max_rank = int(body.get("max_rank") or 0)
    min_rank = int(body.get("min_rank") or 0)

    if not upc and not itemid and not title:
        raise HTTPException(
            status_code=400,
            detail="At least one of upc, itemid, or title is required",
        )

    # Zero-pad 11-digit UPCs → UPC-A
    if len(upc) == 11 and upc.isdigit():
        upc = "0" + upc

    row = _SourceRow(row_idx=0, upc=upc, itemid=itemid, title=title, brand=brand)
    source_dict = row.as_source_dict()
    # Round-robins UPC/ItemID/Title search across every configured SP-API store
    # (same public catalog data either way — just doubles sustained throughput
    # via two independent per-store rate-limit buckets); see runner.py's
    # _run_pipeline for the same change on the full Offer Analysis pipeline.
    api = get_multi_store_catalog_api()

    # Collect (normalized_item, source_label) from all tiers.
    raw_candidates: list[tuple[dict, str]] = []

    if upc:
        # _tier1_upc returns (matched, kw_unverified) -- barcode-confirmed hits
        # vs. Pass-4 keyword-fallback hits whose barcode does NOT match the
        # searched UPC (often the same product under a different Amazon
        # UPC/ASIN). This caller was still unpacking it as a single dict (a
        # pre-tuple calling convention -- confirmed live 2026-09-22: crashed
        # with AttributeError on every UPC search), while the full Analytics
        # run's caller (services/analytics/runner.py ~line 1691) already
        # unpacks and tags both halves correctly. Matched here to that
        # standard: "UPC" gets full UPC credit in scoring below, "UPC-KW"
        # does not (still barcode/UPC-string-scoped search either way -- no
        # title/brand tier is involved, matching "only the UPC was searched").
        tier1_matched, tier1_kw = _tier1_upc(api, [row], run_id=0)
        for items in tier1_matched.values():
            for it in items:
                raw_candidates.append((it, "UPC"))
        for items in tier1_kw.values():
            for it in items:
                raw_candidates.append((it, "UPC-KW"))

    if itemid:
        tier2 = _tier2_itemid(api, [row], run_id=0)
        for items in tier2.values():
            for it in items:
                raw_candidates.append((it, "ItemID"))

    if title:
        tier3 = _tier3_title(api, [row], max_pages=3, run_id=0)
        for items in tier3.values():
            for it in items:
                raw_candidates.append((it, "Title"))

    # Deduplicate by ASIN, union sources.
    by_asin: dict[str, tuple[dict, list[str]]] = {}
    for item, src_label in raw_candidates:
        asin = (item.get("asin") or "").strip().upper()
        if not asin:
            continue
        if asin in by_asin:
            prev_item, prev_srcs = by_asin[asin]
            merged_srcs = list(dict.fromkeys(prev_srcs + [src_label]))
            by_asin[asin] = (prev_item, merged_srcs)
        else:
            by_asin[asin] = (item, [src_label])

    # Score each unique ASIN in-memory (mirrors _upsert_candidate logic, no DB).
    results: list[dict] = []
    for asin, (normalized, sources) in by_asin.items():
        # the same matcher as a full run (the "Scoring method" picked in Quick Search)
        scores, verdict = score_pair(source_dict, normalized, method=scoring_method, mode=mode, sources=sources)
        conf = float(scores.get("confidence_score") or 0)

        sales_rank = normalized.get("sales_rank")
        if max_rank > 0 and sales_rank is not None and int(sales_rank) > max_rank:
            verdict = "not_approved"
        # min_rank excludes unranked items (null BSR) — same logic as the run filter.
        if min_rank > 0 and (sales_rank is None or int(sales_rank) < min_rank):
            verdict = "not_approved"

        # Dimensions, storage fee, and list price all come from the SAME raw
        # SP-API item this search already fetched (normalize_amazon_item keeps
        # the full response as `_raw`) -- no extra API call, same approach
        # services/analytics/eligibility_check.py already uses for a full
        # Analytics run's storage-fee enrichment (its own docstring: "computed
        # from the Amazon dimensions ALREADY stored ... no extra API call").
        # Quick Search fetches the identical data but was discarding it.
        raw_attrs = ((normalized.get("_raw") or {}).get("attributes") or {})
        dims = extract_dimensions(raw_attrs)
        storage_offpeak = storage_peak = None
        if all(dims.get(k) is not None for k in ("length_cm", "width_cm", "height_cm", "weight_g")):
            storage_offpeak, storage_peak = calc_storage_fee(
                dims["length_cm"], dims["width_cm"], dims["height_cm"], dims["weight_g"],
            )
        list_price = None
        lp_list = raw_attrs.get("list_price") or []
        if isinstance(lp_list, list) and lp_list and isinstance(lp_list[0], dict):
            list_price = lp_list[0].get("value")

        results.append({
            "asin":              asin,
            "title":             normalized.get("title") or "",
            "brand":             normalized.get("brand") or "",
            "manufacturer":      normalized.get("manufacturer") or "",
            "upc":               normalized.get("upc") or "",
            "ean":               normalized.get("ean") or "",
            "gtin":              normalized.get("gtin") or "",
            "mpn":               normalized.get("mpn") or "",
            "sales_rank":        sales_rank,
            "sales_rank_category": normalized.get("sales_rank_category") or "",
            "confidence":        round(conf, 1),
            "verdict":           verdict,
            "sources":           sources,
            "scores":            scores,
            "list_price":        list_price,
            "length_in":         dims["length_in"],
            "width_in":          dims["width_in"],
            "height_in":         dims["height_in"],
            "weight_lb":         dims["weight_lb"],
            "storage_fee_offpeak": storage_offpeak,
            "storage_fee_peak":    storage_peak,
        })

    # Context filter: when the user provides a brand or title, keep only
    # candidates where ALL significant words (>2 chars) from that context
    # appear in the Amazon brand + title.  This prevents the search from
    # returning unrelated products that happened to carry the same MPN/UPC.
    # Example: title="smith & nephew" → only keep listings that contain
    # both "smith" and "nephew" somewhere in the Amazon brand or title.
    context_text = (brand or title or "").strip().lower()
    if context_text:
        import re as _re
        context_words = [w for w in _re.findall(r'\b[a-z]{3,}\b', context_text)]
        if context_words:
            def _context_matches(r: dict) -> bool:
                haystack = (
                    (r.get("brand") or "") + " " +
                    (r.get("manufacturer") or "") + " " +
                    (r.get("title") or "")
                ).lower()
                return all(w in haystack for w in context_words)
            results = [r for r in results if _context_matches(r)]

    results.sort(key=lambda x: x["confidence"], reverse=True)
    return {"candidates": results, "total": len(results)}