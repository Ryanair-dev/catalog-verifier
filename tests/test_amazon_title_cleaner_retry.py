import pytest

from services.analytics.data_cleaning import amazon_title_cleaner as atc


def test_retries_then_keeps_the_batches_that_worked(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: object())
    monkeypatch.setattr(atc, "BATCH_SIZE", 2)
    calls = {}

    def fake(client, batch, run_id=None, require_usage=True):
        calls[batch[0]] = calls.get(batch[0], 0) + 1
        if batch[0] == "flaky" and calls["flaky"] == 1:
            raise ValueError("Expecting ',' delimiter")          # malformed JSON once, fine on retry
        if batch[0] == "broken":
            raise ValueError("Expecting ',' delimiter")          # never works
        return [t.upper() for t in batch], 1, 1

    monkeypatch.setattr(atc, "_clean_batch_with_usage", fake)
    with pytest.raises(atc.PartialCleanup) as e:
        atc.clean_amazon_titles(["ok1", "ok2", "flaky", "f2", "broken", "b2"])
    assert e.value.partial == {"ok1": "OK1", "ok2": "OK2", "flaky": "FLAKY", "f2": "F2"}
    assert e.value.failed_titles == 2 and calls["broken"] == 1 + atc.BATCH_RETRIES
