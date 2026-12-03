from services import azure_sql, po_automation


def test_split_of_watched_po_is_watched_with_parents_recipients(monkeypatch):
    added_calls = []
    monkeypatch.setattr(po_automation, "add_to_watchlist",
                        lambda pos, note="", recipients=None: added_calls.append((pos, note, recipients)) or 1)
    tree = {53973: [53995], 53995: [54010]}            # split, then a split of the split
    monkeypatch.setattr(azure_sql, "find_split_children",
                        lambda ids: {p: tree[p] for p in ids if p in tree})
    wl = [{"po_number": 53973, "recipients_override": ["Raiann@fordmed.com", "AviS@fordmed.com"]},
          {"po_number": 50000, "recipients_override": None}]
    assert po_automation.watch_split_pos(wl) == [53995, 54010]
    assert added_calls[0] == ([53995], "split of 53973", ["Raiann@fordmed.com", "AviS@fordmed.com"])
    assert added_calls[1][1] == "split of 53995"


def test_split_lookup_failure_is_harmless(monkeypatch):
    def boom(ids): raise RuntimeError("azure down")
    monkeypatch.setattr(azure_sql, "find_split_children", boom)
    assert po_automation.watch_split_pos([{"po_number": 1, "recipients_override": None}]) == []
