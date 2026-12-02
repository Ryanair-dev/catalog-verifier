import sqlite3

from services import vendor_offers as vo


def test_best_offer_ignores_rows_older_than_the_vendors_latest_file(tmp_path, monkeypatch):
    from services import database
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "t.db")
    vo.init_schema()
    with sqlite3.connect(tmp_path / "t.db") as c:
        vid = c.execute("SELECT vendor_id FROM vo_vendors WHERE vendor_name='Cencora'").fetchone()[0]
        rows = [("old", "792850743991", 5.30, None, "2026-10-27"),     # stale row, cheaper
                ("cur", "792850743991", 6.05, 1, "2026-12-02")]        # today's file
        for key, upc, cost, qpc, seen in rows:
            c.execute("INSERT INTO vo_vendor_offers (offer_key, vendor_id, vendor_item_id, upc, cost, qty_per_case,"
                      " first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?)", (key, vid, "10229476", upc, cost, qpc, seen, seen))
        best = c.execute("SELECT cost, last_seen FROM vo_vendor_best_offer WHERE upc='792850743991'").fetchall()
    assert best == [(6.05, "2026-12-02")]
