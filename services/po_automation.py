"""
PO Analytics automation — day-before-ETA trigger, driven entirely by Azure's
own Monday.com mirror (zero Monday API calls — see services/monday_eta.py).

Scope (2026-10-09, revised): the Inbound Shipments board tracks POs for the
WHOLE company, not just the ecommerce/Amazon side — so this automation only
ever acts on a user-curated WATCHLIST of PO numbers (`po_automation_watchlist`)
saved via the Automation Settings page, never the full board. Checked once a
day at 12:00 America/New_York (was hourly-over-everything in the first cut of
this feature) — a small, explicit list doesn't need hourly polling.

Trigger rule (confirmed with the user, 2026-10-09): fire once per watched PO
when its tracked ETA is TOMORROW (the golden rule — a day's notice) OR already
TODAY or earlier (covers a same-day ETA revision that skips the normal
day-before window, and is a safe catch-up for a cycle that was somehow
missed). A single rule — "current eta <= tomorrow, and we haven't already
sent for this PO" — covers both cases without needing to track *why* the eta
changed. Once sent for a PO, it is never re-sent, even if the ETA moves again
afterward.

No gating on Monday's own receiving status (it'll just say "Ordered" the
whole time pre-arrival, so it carries no signal for this trigger) beyond
excluding the two unambiguous terminal states (Received/Cancelled).

Each fire calls `services.analytics.po_analytics.gather(..., require_received
=False)` — the PO is used in whatever SellerCloud status it's actually in,
with "PO qty" switched to the ORDERED quantity (nothing has arrived yet) —
then emails the resulting workbook via services.graph_mail to whoever should
receive THAT PO: each watched PO carries its own optional recipient override
(`po_automation_watchlist.recipients_json`, 2026-10-13) — e.g. a different
buyer per brand/vendor — falling back to the tool-wide default list when a
PO has none of its own.

No master on/off switch (removed 2026-10-13c) — the watchlist itself is the
real on/off control: nothing is ever checked or sent for a PO unless it was
explicitly added. `automation_recipients.enabled` still exists in the
schema (shared, generic storage — `routers/settings.py`) but `check_and_
trigger()` no longer reads it for 'po_analytics'.

`automation_recipients` is a small generic table (keyed by an arbitrary
`tool` string) so another automated tool can reuse the same settings-page
machinery later without a schema change — only 'po_analytics' is actually
wired to a real trigger today.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from zoneinfo import ZoneInfo

from services import database, graph_mail, monday_eta
from services.analytics import po_analytics

log = logging.getLogger(__name__)

_TZ = ZoneInfo("America/New_York")
TOOL_KEY = "po_analytics"

# How far back an already-elapsed ETA is still treated as "due" (a short
# catch-up window for a daily check genuinely missed — e.g. the server was
# down that day). Anything older than this is just not relevant to send now.
_DUE_LOOKBACK_DAYS = 3

# No positive status is required to fire (per the user: it'll just say
# "Ordered" pre-arrival, which carries no signal). But a PO that's already
# Received or Cancelled is categorically done — this automation is forward-
# looking, so those are excluded regardless of ETA. Everything else (Back
# Order, Invoice Uploaded, exception states like "FDA not released", etc.)
# still fires — flagged to the user as worth revisiting if an exception
# status turns out to be noisy in practice.
_EXCLUDE_STATUSES = {"Received", "Cancelled"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS po_eta_automation (
    po_number      INTEGER PRIMARY KEY,
    first_seen_eta TEXT,
    last_eta       TEXT,
    status         TEXT,
    sent_at        TEXT,
    sent_for_eta   TEXT,
    last_error     TEXT,
    created_at     TEXT DEFAULT (datetime('now')),
    updated_at     TEXT DEFAULT (datetime('now'))
);
-- vendor/goods/amount (2026-10-16): the Awaiting Analysis panel's hover
-- detail, straight off the same Inbound Shipments board row.
CREATE TABLE IF NOT EXISTS automation_recipients (
    tool            TEXT PRIMARY KEY,
    recipients_json TEXT DEFAULT '[]',
    enabled         INTEGER DEFAULT 0,
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS po_automation_watchlist (
    po_number       INTEGER PRIMARY KEY,
    note            TEXT DEFAULT '',
    recipients_json TEXT,
    added_at        TEXT DEFAULT (datetime('now'))
);
"""


def init_schema() -> None:
    with database._LOCK, database._connect() as conn:
        conn.executescript(SCHEMA)
        # Additive migration (2026-10-12): the generated report is now kept
        # so the Archive table can offer it for download later, not just
        # emailed once and discarded.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(po_eta_automation)").fetchall()}
        if "report_filename" not in cols:
            conn.execute("ALTER TABLE po_eta_automation ADD COLUMN report_filename TEXT")
        if "report_blob" not in cols:
            conn.execute("ALTER TABLE po_eta_automation ADD COLUMN report_blob BLOB")
        # Additive migration (2026-10-13): per-PO recipient override — a PO
        # can go to a different set of people than the tool-wide default
        # (NULL = "use the default recipients below", a real list = override
        # just for this PO).
        wl_cols = {r[1] for r in conn.execute("PRAGMA table_info(po_automation_watchlist)").fetchall()}
        if "recipients_json" not in wl_cols:
            conn.execute("ALTER TABLE po_automation_watchlist ADD COLUMN recipients_json TEXT")
        # Additive migration (2026-10-16): vendor/description-of-goods/amount,
        # straight off the Inbound Shipments board, for the Awaiting Analysis
        # panel's hover detail.
        for col in ("vendor", "goods", "amount"):
            if col not in cols:
                conn.execute(f"ALTER TABLE po_eta_automation ADD COLUMN {col} TEXT")


# --------------------------------------------------------------------------- #
# Watchlist (the user-curated "these are my ecommerce POs" list)
# --------------------------------------------------------------------------- #

def get_watchlist() -> list[dict]:
    """Every watched PO, with its last-known tracking info if any (so the
    Settings page can show the current ETA/status/sent-state inline), plus
    the EFFECTIVE recipient list it will actually be sent to: its own
    per-PO override if it has one, else the tool-wide default. `recipients`
    is always the resolved list; `recipients_override` is the raw per-PO
    value (None when this PO just uses the default)."""
    default_recipients = get_recipients(TOOL_KEY)["recipients"]
    with database._connect() as conn:
        rows = conn.execute(
            """
            SELECT w.po_number, w.note, w.added_at, w.recipients_json,
                   t.last_eta, t.status, t.sent_at, t.last_error,
                   t.vendor, t.goods, t.amount
            FROM po_automation_watchlist w
            LEFT JOIN po_eta_automation t ON t.po_number = w.po_number
            ORDER BY w.added_at DESC
            """
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        override = json.loads(d.pop("recipients_json") or "null")
        d["recipients_override"] = override
        d["recipients"] = override if override else default_recipients
        out.append(d)
    return out


def watch_split_pos(watchlist: list[dict]) -> list[int]:
    """Add every split of a watched PO to the watchlist (same recipients override), so it's
    tracked on ITS OWN Monday item. A split is a separate Inbound Shipments item with its own
    ETA, while the parent often sits at "Back Order" with no ETA forever -- PO 53973 -> split
    53995 arrived 12-02 and no report went out (2026-12-03). Follows splits of splits.
    Best-effort: an Azure error just means no new splits this cycle."""
    from services import azure_sql
    override = {w["po_number"]: w.get("recipients_override") for w in watchlist}
    known, frontier, added = set(override), list(override), []
    try:
        for _ in range(3):                         # parent -> split -> split of a split
            children = azure_sql.find_split_children(frontier)
            frontier = []
            for parent, kids in children.items():
                for kid in kids:
                    if kid in known:
                        continue
                    known.add(kid)
                    override[kid] = override.get(parent)
                    add_to_watchlist([kid], note=f"split of {parent}", recipients=override[kid])
                    added.append(kid)
                    frontier.append(kid)
            if not frontier:
                break
    except Exception:  # noqa: BLE001
        log.exception("[po_automation] split lookup failed")
    if added:
        log.info("[po_automation] watching split PO(s) %s", added)
    return added


def add_to_watchlist(po_numbers: list[int], note: str = "", recipients: list[str] | None = None) -> int:
    """Adds PO numbers to the watchlist (no-op for ones already present,
    other than updating their recipients). `recipients=None` means "don't
    set a per-PO override" — re-adding an already-watched PO with recipients
    omitted leaves its existing override (if any) untouched; passing a real
    list sets/replaces it. Returns how many were newly added (not counting
    POs that already existed and just had their recipients updated)."""
    recipients_json = json.dumps(recipients) if recipients is not None else None
    added = 0
    with database._LOCK, database._connect() as conn:
        existing = set()
        if po_numbers:
            placeholders = ",".join("?" * len(po_numbers))
            existing = {
                r[0] for r in conn.execute(
                    f"SELECT po_number FROM po_automation_watchlist WHERE po_number IN ({placeholders})",
                    po_numbers,
                ).fetchall()
            }
        for po in po_numbers:
            conn.execute(
                """
                INSERT INTO po_automation_watchlist (po_number, note, recipients_json) VALUES (?, ?, ?)
                ON CONFLICT(po_number) DO UPDATE SET
                    recipients_json = COALESCE(excluded.recipients_json, po_automation_watchlist.recipients_json)
                """,
                (po, note, recipients_json),
            )
            if po not in existing:
                added += 1
    return added


def refresh_tracking_for(po_numbers: list[int]) -> int:
    """Pull the CURRENT Monday tracking data (ETA/status/vendor/goods/amount)
    for exactly these PO numbers, right now -- rather than waiting for the
    next scheduled check (at most once a day, at noon) or a manual "Check
    now" click.

    Fixes a real reported gap: a PO added any time other than right before
    the daily check genuinely had no po_eta_automation row at all (it's only
    ever created by check_and_trigger()'s own _upsert_tracking call), so the
    Awaiting Analysis panel showed it with a blank ETA until the next check
    cycle happened to run -- which, from the user's side, looked exactly
    like "the ETA didn't pull until I hit refresh" even though nothing was
    actually broken in the scheduler itself; the newly-added PO just hadn't
    been tracked yet. Called right after add_to_watchlist() so the panel
    shows a real ETA the moment a PO is added, not after the next check.

    Returns how many of the requested POs were actually found on the live
    Monday mirror (0 is a legitimate possibility, e.g. the board hasn't
    created that PO's item yet) -- never raises; a failed Azure pull here
    just means the ETA stays blank until the next scheduled/manual check,
    same as before this function existed."""
    po_set = {p for p in po_numbers if p}
    if not po_set:
        return 0
    items = monday_eta.fetch_inbound_items(sorted(po_set))
    relevant = [it for it in items if it.get("po_number") in po_set]
    _upsert_tracking(relevant)
    return len(relevant)


def remove_from_watchlist(po_number: int) -> bool:
    with database._LOCK, database._connect() as conn:
        cur = conn.execute("DELETE FROM po_automation_watchlist WHERE po_number=?", (po_number,))
        return cur.rowcount > 0


# --------------------------------------------------------------------------- #
# Recipient settings (read by the Settings page / routers)
# --------------------------------------------------------------------------- #

def get_recipients(tool: str) -> dict:
    with database._connect() as conn:
        row = conn.execute(
            "SELECT recipients_json, enabled FROM automation_recipients WHERE tool=?",
            (tool,),
        ).fetchone()
    if not row:
        return {"tool": tool, "recipients": [], "enabled": False}
    return {
        "tool": tool,
        "recipients": json.loads(row["recipients_json"] or "[]"),
        "enabled": bool(row["enabled"]),
    }


def set_recipients(tool: str, recipients: list[str], enabled: bool) -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute(
            """
            INSERT INTO automation_recipients (tool, recipients_json, enabled, updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(tool) DO UPDATE SET
                recipients_json = excluded.recipients_json,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (tool, json.dumps(list(recipients)), 1 if enabled else 0),
        )
    # No backlog-seeding step here (unlike the first cut of this feature):
    # since the watchlist is a small, user-curated list, there's no flood
    # risk — if someone adds a PO and turns this on, they clearly want it
    # checked, including right away if it's already due.


# --------------------------------------------------------------------------- #
# Trigger check
# --------------------------------------------------------------------------- #

def _today_et() -> dt.date:
    return dt.datetime.now(_TZ).date()


def _upsert_tracking(items: list[dict]) -> None:
    with database._LOCK, database._connect() as conn:
        for it in items:
            po = it.get("po_number")
            if not po:
                continue
            eta = it.get("eta_to_warehouse")
            status = it.get("status")
            conn.execute(
                """
                INSERT INTO po_eta_automation
                    (po_number, first_seen_eta, last_eta, status, vendor, goods, amount, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(po_number) DO UPDATE SET
                    last_eta = excluded.last_eta,
                    status = excluded.status,
                    vendor = excluded.vendor,
                    goods = excluded.goods,
                    amount = excluded.amount,
                    updated_at = excluded.updated_at
                """,
                (po, eta, eta, status, it.get("vendor"), it.get("goods"), it.get("amount")),
            )


def _compute_due(conn) -> list[int]:
    """Watched PO numbers currently due per the trigger rule (eta within the
    lookback window through tomorrow, not already sent, not Received/
    Cancelled). JOINed against the watchlist directly — so a PO can never
    fire just because a stale tracking row happens to linger from before it
    was added to (or after it's removed from) the watchlist."""
    today = _today_et()
    tomorrow = today + dt.timedelta(days=1)
    earliest_relevant = today - dt.timedelta(days=_DUE_LOOKBACK_DAYS)
    rows = conn.execute(
        """
        SELECT t.po_number, t.last_eta, t.status
        FROM po_eta_automation t
        JOIN po_automation_watchlist w ON w.po_number = t.po_number
        WHERE t.sent_at IS NULL AND t.last_eta IS NOT NULL
        """
    ).fetchall()
    due: list[int] = []
    for r in rows:
        if (r["status"] or "") in _EXCLUDE_STATUSES:
            continue
        try:
            eta = dt.date.fromisoformat(r["last_eta"])
        except ValueError:
            continue
        if earliest_relevant <= eta <= tomorrow:
            due.append(r["po_number"])
    return due


def _run_and_send_one(po_number: int, recipients: list[str]) -> tuple[str, bytes]:
    """Runs PO Analytics for one PO (ordered-qty mode) and emails the result
    to the given recipients (the caller has already resolved per-PO override
    vs. default). Returns (filename, blob) so the caller can archive it for
    later download — raises on any failure, caller records it."""
    gathered = po_analytics.gather([po_number], require_received=False)
    blob = po_analytics.enrich_and_build(gathered)
    filename = po_analytics.po_analytics_filename(
        gathered.get("resolved_po_numbers") or [po_number], gathered["brand_label"]
    )
    subject = f"PO Analytics (automated) — {filename.rsplit('.', 1)[0]}"
    body = (
        f"<p>Automated PO Analytics for PO <b>{po_number}</b>, generated the day "
        f"before its tracked ETA on the Inbound Shipments board.</p>"
        f"<p>Figures in the attached report are based on <b>ordered</b> quantity — "
        f"nothing has been received yet.</p>"
    )
    graph_mail.send_mail(recipients, subject, body, attachments=[(filename, blob)])
    return filename, blob


def get_report(po_number: int) -> tuple[str, bytes] | None:
    """The archived report for a PO, if one was ever generated — None if the
    PO hasn't been analyzed yet (or was never watched)."""
    with database._connect() as conn:
        row = conn.execute(
            "SELECT report_filename, report_blob FROM po_eta_automation WHERE po_number=?",
            (po_number,),
        ).fetchone()
    if not row or not row["report_blob"]:
        return None
    return row["report_filename"] or f"PO {po_number}.xlsx", bytes(row["report_blob"])


def check_and_trigger() -> dict:
    """One check cycle: pull the live Monday mirror, update tracking for
    WATCHED POs only, and run+email PO Analytics for every watched PO that
    just became due. Best-effort per PO — one PO's failure (SellerCloud
    error, no recipients, etc.) is recorded on that PO's own row and does not
    block the others. Returns a summary.

    No master on/off switch here (removed 2026-10-13c, per the user: "why
    would we need that toggle if we always need the analytics sent the day
    before the ETA" — correct, the watchlist itself is already the real
    on/off control: a PO isn't checked/sent at all unless someone explicitly
    added it)."""
    watchlist = get_watchlist()
    watch = {w["po_number"] for w in watchlist}
    summary = {"checked": 0, "due": 0, "sent": 0, "errors": []}
    if not watch:
        return summary  # nothing saved to watch yet — don't touch Azure at all
    added_splits = watch_split_pos(watchlist)
    if added_splits:
        summary["splits_added"] = added_splits
        watchlist = get_watchlist()
        watch = {w["po_number"] for w in watchlist}

    items = monday_eta.fetch_inbound_items()
    relevant = [it for it in items if it.get("po_number") in watch]
    if not relevant:
        # fetch_inbound_items() swallows Azure errors and returns [] -- carrying
        # on would compute "due" from the LAST cycle's stale ETAs. Confirmed
        # live 2026-11-04: PO 52486's ETA moved 11-06 -> 11-04 on Monday at
        # 11-02 14:05 ET, yet the 11-03 noon cycle updated zero tracking rows
        # (all 60 still stamped 11-02 17:00 UTC) while still sending two POs
        # off stale data -- so 52486 was silently skipped. Abort instead; the
        # scheduler loop retries an aborted cycle (see _loop).
        summary["aborted"] = (f"Monday mirror returned {len(items)} board items but none of the "
                              f"{len(watch)} watched POs (Azure read failed?) -- skipped this cycle "
                              f"rather than acting on stale ETAs")
        log.warning("[po_automation] %s", summary["aborted"])
        return summary
    _upsert_tracking(relevant)
    summary["checked"] = len(relevant)

    with database._connect() as conn:
        due = _compute_due(conn)

    summary["due"] = len(due)
    by_po = {w["po_number"]: w for w in watchlist}
    for po in due:
        # Each PO goes to its own recipients if it has an override, else the
        # tool-wide default — get_watchlist() already resolved that for us.
        recipients = (by_po.get(po) or {}).get("recipients") or []
        if not recipients:
            summary["errors"].append(
                {"po": po, "error": "no recipients configured (neither PO-specific nor default)"}
            )
            with database._LOCK, database._connect() as conn:
                conn.execute(
                    "UPDATE po_eta_automation SET last_error=? WHERE po_number=?",
                    ("no recipients configured", po),
                )
            continue
        try:
            filename, blob = _run_and_send_one(po, recipients)
            summary["sent"] += 1
            with database._LOCK, database._connect() as conn:
                conn.execute(
                    "UPDATE po_eta_automation SET sent_at=datetime('now'), "
                    "sent_for_eta=last_eta, last_error=NULL, "
                    "report_filename=?, report_blob=? WHERE po_number=?",
                    (filename, blob, po),
                )
        except Exception as exc:  # noqa: BLE001
            log.exception("[po_automation] PO %s failed", po)
            summary["errors"].append({"po": po, "error": str(exc)[:300]})
            with database._LOCK, database._connect() as conn:
                conn.execute(
                    "UPDATE po_eta_automation SET last_error=? WHERE po_number=?",
                    (str(exc)[:500], po),
                )
    return summary


# --------------------------------------------------------------------------- #
# Daily (12:00 America/New_York) scheduler
# --------------------------------------------------------------------------- #

_thread: threading.Thread | None = None
_stop = threading.Event()
_running = threading.Event()
_RETRY_EVERY_S = 900   # 15 min between retries of a failed/aborted cycle
_RETRY_MAX = 12        # -> keeps trying until ~15:00 ET, well within the due window
_last_cycle: dict = {}


def _record_cycle(ok: bool, error: str | None, summary: dict | None) -> None:
    """Last scheduled cycle's outcome, surfaced via scheduler_status() so a
    failed noon run is visible in Settings > Tasks Running."""
    _last_cycle.clear()
    _last_cycle.update({
        "at": dt.datetime.now(_TZ).isoformat(timespec="seconds"),
        "ok": ok, "error": error,
        "sent": (summary or {}).get("sent"), "due": (summary or {}).get("due"),
    })


def next_run_time(now: dt.datetime | None = None) -> dt.datetime:
    """Next 12:00 America/New_York at or after `now`."""
    now = now or dt.datetime.now(_TZ)
    target = now.replace(hour=12, minute=0, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return target


def _loop() -> None:
    while not _stop.is_set():
        target = next_run_time()
        log.info("[po_automation] next scheduled check: %s", target.isoformat())
        while not _stop.is_set():
            remaining = (target - dt.datetime.now(_TZ)).total_seconds()
            if remaining <= 0:
                break
            if _stop.wait(min(remaining, 300)):   # re-check every 5 min (DST/clock)
                return
        if _stop.is_set():
            return
        # A failed/aborted cycle (Azure down, Monday mirror unreadable) is
        # retried every _RETRY_EVERY_S up to _RETRY_MAX times instead of
        # waiting a whole day -- a missed noon cycle is exactly how a
        # day-before-ETA email gets skipped (2026-11-04, PO 52486).
        for attempt in range(_RETRY_MAX + 1):
            ok = False
            try:
                _running.set()
                summary = check_and_trigger()
                ok = not summary.get("aborted")
                if summary["sent"] or summary["errors"] or not ok:
                    log.info("[po_automation] check cycle: %s", summary)
                _record_cycle(ok, summary.get("aborted"), summary)
            except Exception as exc:  # noqa: BLE001
                log.exception("[po_automation] check cycle failed")
                _record_cycle(False, str(exc)[:300], None)
            finally:
                _running.clear()
            if ok or attempt == _RETRY_MAX:
                break
            log.warning("[po_automation] retrying check cycle in %ds (attempt %d/%d)",
                        _RETRY_EVERY_S, attempt + 1, _RETRY_MAX)
            if _stop.wait(_RETRY_EVERY_S):
                return
        _stop.wait(120)   # step past noon before recomputing the next run


def start_scheduler() -> None:
    """Start the daily (12:00 ET) check thread (idempotent). Called on app startup."""
    global _thread
    if _thread and _thread.is_alive():
        return
    init_schema()
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="po-eta-automation", daemon=True)
    _thread.start()
    log.info("[po_automation] daily scheduler started (12:00 America/New_York)")


def stop_scheduler() -> None:
    _stop.set()


def scheduler_status() -> dict:
    with database._connect() as conn:
        tracked = conn.execute("SELECT COUNT(*) FROM po_eta_automation").fetchone()[0]
        sent = conn.execute("SELECT COUNT(*) FROM po_eta_automation WHERE sent_at IS NOT NULL").fetchone()[0]
        watched = conn.execute("SELECT COUNT(*) FROM po_automation_watchlist").fetchone()[0]
    return {
        "running_now": _running.is_set(),
        "scheduler_alive": bool(_thread and _thread.is_alive()),
        "next_run": next_run_time().isoformat(),
        "timezone": "America/New_York",
        "watched_pos": watched,
        "tracked_pos": tracked,
        "sent_pos": sent,
        "last_cycle": dict(_last_cycle) or None,
    }
