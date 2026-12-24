"""
Reorder Analytics (Toolbox) -- what to buy again for a SKU prefix or brand.

GET  /api/reorder-analytics/brands             -- brand names for the picker
POST /api/reorder-analytics/run                -- summary + rows to order (~25 s, no Keepa/AI)
GET  /api/reorder-analytics/{result_id}/download -- the workbook (kept 14 days)
"""
from __future__ import annotations

import logging
import threading
import uuid

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import Response

from services import azure_sql, job_results
from services import reorder_analytics as ra

log = logging.getLogger(__name__)
router = APIRouter()
_BUSY = threading.BoundedSemaphore(2)     # each run opens up to 4 Azure connections


@router.get("/reorder-analytics/brands")
def brands() -> dict:
    if not azure_sql.is_configured():
        return {"brands": []}
    status = azure_sql.catalog_status()
    if status["source"] is None:
        return {"brands": []}             # still loading: typing a brand works without the list
    rows, _live, _at = azure_sql.fetch_rows_info(allow_saved=True)
    names: dict = {}
    for r in rows:
        if r["BrandName"] and r["Status"] == "Active" and r["CompanyName"] in ("Ford Medical, LLC", "Turba"):
            names.setdefault(r["BrandName"].lower(), r["BrandName"])
    return {"brands": sorted(names.values(), key=str.lower)}


@router.post("/reorder-analytics/run")
def run(body: dict = Body(...)) -> dict:
    if not azure_sql.is_configured():
        raise HTTPException(503, "Azure SQL isn't configured, so sales and stock can't be read.")
    try:
        lead = int(body.get("lead_days", ra.DEFAULT_LEAD_DAYS))
        hold = int(body.get("hold_days", ra.DEFAULT_HOLD_DAYS))
    except (TypeError, ValueError):
        raise HTTPException(400, "Lead time and days to hold must be whole numbers.")
    if not _BUSY.acquire(blocking=False):
        raise HTTPException(429, "Two reorder reports are already running. Try again in a minute.")
    try:
        out = ra.run(str(body.get("mode") or "prefix"), str(body.get("value") or ""), lead, hold,
                     str(body.get("basis") or "avg"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("[reorder] run failed")
        raise HTTPException(502, f"Could not read sales or stock: {str(exc)[:200]}")
    finally:
        _BUSY.release()
    result_id = uuid.uuid4().hex[:12]
    job_results.save(result_id, "reorder_analytics", "Reorder Analytics", out["filename"], out.pop("blob"))
    return {"result_id": result_id, **out}


@router.get("/reorder-analytics/{result_id}/download")
def download(result_id: str) -> Response:
    meta, blob = job_results.meta(result_id), job_results.load_blob(result_id)
    if not meta or not blob or meta.get("kind") != "reorder_analytics":
        raise HTTPException(404, "This report is no longer saved. Run it again.")
    return Response(blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{meta["filename"]}"'})
