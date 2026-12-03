"""Title-cleanup fallback (2026-12-03): a batch Claude cannot answer is cleaned by OpenAI, the caller learns
about it through fallback_notes, Claude is dropped after 3 failed batches, and the runner no longer labels a
provider outage "stopped on a program error".

    python -m pytest -q tests/scoring/test_title_cleaner_fallback.py
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import harness

harness.use_scoring_db(Path(tempfile.mkdtemp()))

from services.analytics.data_cleaning import amazon_title_cleaner as tc  # noqa: E402


def _titles(n):
    return [f"Amazon Product Title Number {i}" for i in range(n)]


@pytest.fixture()
def fake_providers(monkeypatch):
    """Claude always fails; OpenAI cleans. Returns the call counters."""
    calls = {"claude": 0, "openai": 0}

    def claude_dead(client, batch, run_id=None, require_usage=True):
        calls["claude"] += 1
        raise ConnectionError("Connection error.")

    def openai_ok(client, batch, run_id=None):
        calls["openai"] += 1
        return [t.lower() for t in batch]

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(tc, "_clean_batch_with_usage", claude_dead)
    monkeypatch.setattr(tc, "_clean_batch_openai", openai_ok)
    monkeypatch.setattr(tc, "_openai_client", lambda: object())
    import types, sys
    sys.modules.setdefault("anthropic", types.SimpleNamespace(Anthropic=lambda api_key=None: object()))
    return calls


def test_claude_outage_still_cleans_everything(fake_providers):
    notes = []
    out = tc.clean_amazon_titles(_titles(90), run_id=None, fallback_notes=notes)   # 5 batches of 20
    assert len(out) == 90 and all(v == k.lower() for k, v in out.items())
    assert notes and notes[0]["batches"] == 5 and notes[0]["titles"] == 90
    assert "Connection error" in notes[0]["error"]


def test_claude_is_dropped_after_three_failures(fake_providers):
    tc.clean_amazon_titles(_titles(200), fallback_notes=[])                        # 10 batches
    # 3 workers can each be inside a Claude call when the 3rd failure lands, so a few more than 3 are
    # possible - but nowhere near all 10 (the old code retried Claude on every batch)
    assert fake_providers["claude"] <= 3 + tc.MAX_WORKERS
    assert fake_providers["openai"] == 10


def test_no_keys_at_all_is_a_plain_error(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(tc, "_openai_client", lambda: None)
    with pytest.raises(RuntimeError, match="Neither"):
        tc.clean_amazon_titles(_titles(5))


def test_openai_also_down_fails_like_before(fake_providers, monkeypatch):
    def openai_dead(client, batch, run_id=None):
        raise ConnectionError("openai down too")
    monkeypatch.setattr(tc, "_clean_batch_openai", openai_dead)
    with pytest.raises(RuntimeError, match="failed for"):
        tc.clean_amazon_titles(_titles(20), fallback_notes=[])


def test_step_crash_notice_sees_the_provider_cause():
    """The old bug: 'cleanup failed for N batches' wrapped an Anthropic outage, and the run page called it a
    program error. The classifier must now look at the wrapped cause too."""
    from services import database
    from services.analytics import runner
    database.init_db()
    with database._LOCK, database._connect() as c:
        c.execute("INSERT OR REPLACE INTO analytics_runs(id,name,scoring_method) VALUES (77,'t','cascade')")
        c.execute("UPDATE analytics_runs SET ai_notices=NULL WHERE id=77")
    try:
        try:
            raise RuntimeError("Amazon-title cleanup failed for 8 batch(es): Connection error.") \
                from Exception("anthropic.APIConnectionError: Connection error.")
        except RuntimeError as exc:
            runner._note_step_crash(77, "Amazon title cleanup", exc)
        import json
        with database._connect() as c:
            notices = json.loads(c.execute(
                "SELECT ai_notices FROM analytics_runs WHERE id=77").fetchone()[0] or "[]")
        # a provider outage in the cause -> _ai_error_kind recognizes it -> NO "program error" notice
        assert not [n for n in notices if n.get("kind") == "stopped on a program error"], notices
    finally:
        with database._LOCK, database._connect() as c:
            c.execute("DELETE FROM analytics_runs WHERE id=77")


def test_no_claude_key_runs_all_openai_and_says_so(monkeypatch):
    """The gate case from 03.12: a host with only OPENAI_API_KEY must still clean titles, and the banner
    must learn about it (fallback_notes filled even though Claude never existed)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(tc, "_openai_client", lambda: object())
    monkeypatch.setattr(tc, "_clean_batch_openai", lambda client, batch, run_id=None: [t.lower() for t in batch])
    notes = []
    out = tc.clean_amazon_titles(_titles(40), fallback_notes=notes)                # 2 batches
    assert len(out) == 40
    assert notes and notes[0]["batches"] == 2 and notes[0]["titles"] == 40
    assert "no usable Claude client" in notes[0]["error"]


# --------------------------------------------------------------------------------------------------------
# The AI title reader (attr_ai) falls back too (03.12): Claude fails a call -> OpenAI answers it
# --------------------------------------------------------------------------------------------------------

def _fake_clients():
    class DeadClaude:
        class messages:
            @staticmethod
            def create(**kw):
                raise ConnectionError("Connection error.")

    class FakeChoice:
        class message:
            content = '{"items": []}'

    class FakeOpenAI:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    import types
                    return types.SimpleNamespace(choices=[FakeChoice], usage=types.SimpleNamespace(
                        prompt_tokens=10, completion_tokens=5))
    return DeadClaude(), FakeOpenAI()


def test_shared_asker_falls_back_to_openai():
    """agents/ai_fallback.ClaudeFirstAsker: the one asker behind the title reader, the query agent and the
    approval verifier. Claude fails -> OpenAI answers; after 3 Claude failures no 4th Claude call."""
    from services.analytics.matching_core.agents.ai_fallback import ClaudeFirstAsker
    claude, oa = _fake_clients()
    state = {}
    asker = ClaudeFirstAsker("claude-x", "gpt-x", state=state, claude_client=claude, openai_client=oa)
    text, t_in, t_out = asker.ask("system", "user", 100)
    assert text == '{"items": []}' and (t_in, t_out) == (10, 5)
    assert state["used_openai"] == 1 and "Connection error" in state["first_error"]
    asker.ask("system", "user", 100); asker.ask("system", "user", 100)
    assert state["claude_fails"] == 3
    asker.ask("system", "user", 100)                      # straight to OpenAI now
    assert state["claude_fails"] == 3 and state["used_openai"] == 4


def test_attr_ai_asker_uses_the_shared_one_with_module_state():
    from services.analytics.matching_core.agents import attr_ai as aa
    from services.analytics.matching_core.agents.ai_fallback import ClaudeFirstAsker
    aa._reset_fallback()
    asker = aa._Asker()
    assert isinstance(asker, ClaudeFirstAsker)
    assert asker.state is aa._fallback_state              # enrich_run reads the summary from here


def test_query_agent_and_verifier_build_with_only_openai_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    from services.analytics.matching_core.agents.query_agent import create_query_agent
    from services.analytics.matching_core.agents.verification_agent import create_approval_auditor
    assert create_query_agent(api=None).asker is not None
    assert create_approval_auditor().asker is not None
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    import pytest as _pytest
    with _pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        create_query_agent(api=None)


def test_attr_ai_enabled_with_only_openai_key(monkeypatch):
    from services.analytics.matching_core.agents import attr_ai as aa
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    assert aa.enabled()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert not aa.enabled()
