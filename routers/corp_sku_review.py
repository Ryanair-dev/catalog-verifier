"""CORP SKU Review (weekly Monday workbook for Lalita) -- see services/corp_sku_review.py
and docs/features/corp_sku_review.md."""
from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from services import corp_sku_review as csr

router = APIRouter()


@router.get("/corp-sku-review/status")
async def status() -> dict:
    return {**csr.scheduler_status(), "recent": await asyncio.to_thread(csr.recent_runs, 10)}


@router.post("/corp-sku-review/run")
async def run_now(send: bool = True) -> dict:
    """Start a run in the background (same as the Monday one). send=false skips the Teams ping."""
    if csr._running.is_set():
        raise HTTPException(status_code=409, detail="A CORP SKU Review is already running.")
    csr.init_schema()

    def _go():
        try:
            csr.run_once("manual", send=send)
        except Exception:  # noqa: BLE001 -- logged + recorded in corp_sku_review_runs
            pass

    threading.Thread(target=_go, name="corp-sku-review-manual", daemon=True).start()
    return {"started": True}


@router.get("/corp-sku-review/latest/download")
async def latest_download():
    from services import job_results
    for r in await asyncio.to_thread(csr.recent_runs, 20):
        if r.get("job_id"):
            blob = job_results.load_blob(r["job_id"])
            if blob:
                return Response(blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                headers={"Content-Disposition": f'attachment; filename="{r["filename"]}"'})
    raise HTTPException(status_code=404, detail="No CORP SKU Review file yet.")


def list_jobs_for_tasks_panel() -> list[dict]:
    """Settings > Tasks Running: the last few runs (see routers/settings.py tasks_running())."""
    try:
        runs = csr.recent_runs(5)
    except Exception:  # noqa: BLE001 -- table not created yet
        return []
    out = []
    for r in runs:
        s = r.get("summary") or {}
        if r["status"] == "done":
            phase = ("no items today" if s.get("empty") else
                     f"{s.get('items', 0)} items, {s.get('asins_found', 0)} ASINs, "
                     f"{s.get('to_check', 0)} to check -> {r.get('filename') or ''}")
        else:
            phase = r.get("error") or r.get("phase") or ""
        out.append({
            "feature": f"CORP SKU Review ({r['trigger']})",
            "job_id": f"corp-sku-review-{r['id']}",
            "status": {"done": "complete"}.get(r["status"], r["status"]),
            "phase": phase, "done": None, "total": None,
            "started_at": r.get("started_at"), "completed_at": r.get("finished_at"),
        })
    return out
