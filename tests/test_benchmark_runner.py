"""Runner-core tests - no DB, no network, no graph. Covers the 3 eng-review
findings that live in control flow rather than in score_fixture(): pool
reuse across the whole sweep (Finding A1), the interrupt gate before
Command(resume=...) (Finding B1), and environment isolation (Finding B2).
Also covers backoff/resumability (Open Questions 4/5).
"""
from __future__ import annotations

import json

import app.main as main_module
import app.repo as repo
import scripts.benchmark_models as bm


_FIXTURE = {
    "id": "msg-x", "channel": "whatsapp", "body": "hi",
    "category": "answerable", "expected_intent": "faq", "expected_escalate": False,
    "expected_chunk_ids": [], "expected_link_keys": [],
}


class _FakeGraph:
    """invoke_results: a list consumed in order, one per .invoke() call."""

    def __init__(self, invoke_results):
        self._invoke_results = list(invoke_results)
        self.invoke_calls = []

    def invoke(self, payload, config=None):
        self.invoke_calls.append(payload)
        result = self._invoke_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def get_state(self, config):
        return object()  # value is irrelevant - _snapshot_interrupted is monkeypatched directly


def _stub_repo(monkeypatch):
    monkeypatch.setattr(repo, "create_message", lambda **k: "msg-1")
    monkeypatch.setattr(repo, "create_agent_run", lambda **k: "run-1")
    monkeypatch.setattr(repo, "get_model_calls_for_run", lambda run_id: [])


# --- Finding B1: interrupt gate ---

def test_resume_only_called_when_actually_interrupted(monkeypatch):
    _stub_repo(monkeypatch)
    monkeypatch.setattr(main_module, "_snapshot_interrupted", lambda snapshot: True)

    first_pass = {"intent": "faq", "draft": {"sentences": [], "urls": []}, "policy_result": {"passed": True}}
    after_resume = {"intent": "faq", "draft": {"sentences": [], "urls": []}, "policy_result": {"passed": True}}
    graph = _FakeGraph([first_pass, after_resume])

    record = bm.run_one_cell(graph, "free/model-a", _FIXTURE, 1, "test-run")

    assert len(graph.invoke_calls) == 2  # first pass + resume
    assert record["error"] is None
    assert record["score"] is not None  # scoring correctness is test_benchmark_scoring.py's job


def test_resume_skipped_when_not_interrupted(monkeypatch):
    """A real timeout during a run routes straight to reporting/END without
    ever reaching approval (Finding B1's exact risk) - the runner must not
    call Command(resume=...) on a thread that was never parked there.
    """
    _stub_repo(monkeypatch)
    monkeypatch.setattr(main_module, "_snapshot_interrupted", lambda snapshot: False)

    already_terminal = {
        "intent": "other", "run_status": "error", "error_kind": "model_timeout",
        "draft": None, "policy_result": None,
    }
    graph = _FakeGraph([already_terminal])

    record = bm.run_one_cell(graph, "free/model-a", _FIXTURE, 1, "test-run")

    assert len(graph.invoke_calls) == 1  # no resume call
    assert record["error"] is None
    assert record["score"] is not None  # still scored off the already-terminal result


# --- Open Question 4: backoff ---

def test_backoff_retries_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(bm.time, "sleep", lambda s: sleeps.append(s))

    calls = []

    def flaky_invoke(payload, config=None):
        calls.append(payload)
        if len(calls) < 3:
            raise RuntimeError("429 rate limited")
        return {"ok": True}

    graph = type("G", (), {"invoke": staticmethod(flaky_invoke)})()
    result, error = bm._invoke_with_backoff(graph, {"initial": True}, {})

    assert error is None
    assert result == {"ok": True}
    assert len(calls) == 3
    # First call uses the real initial payload; retries resume from checkpoint (None)
    assert calls[0] == {"initial": True}
    assert calls[1] is None
    assert calls[2] is None
    assert sleeps == [2.0, 4.0]  # exponential, 2s then 4s


def test_backoff_exhausted_returns_error_without_raising(monkeypatch):
    monkeypatch.setattr(bm.time, "sleep", lambda s: None)

    def always_fails(payload, config=None):
        raise RuntimeError("still rate limited")

    graph = type("G", (), {"invoke": staticmethod(always_fails)})()
    result, error = bm._invoke_with_backoff(graph, {"initial": True}, {})

    assert result is None
    assert error == "still rate limited"


# --- Finding A1: pool built once ---

def test_pool_built_once_for_whole_sweep(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "_RESULTS_DIR", tmp_path)
    monkeypatch.setenv("BENCHMARK_DATABASE_URL", "postgresql://postgres:PASSWORD@127.0.0.1:5433/benchmark")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:PASSWORD@real-prod-host:5432/postgres")

    build_calls = []
    checkpointers = []

    class _FakeConn:
        def __init__(self):
            self.close_count = 0

        def close(self):
            self.close_count += 1

    class _FakeCheckpointer:
        def __init__(self):
            self.conn = _FakeConn()

    def fake_build():
        build_calls.append(1)
        cp = _FakeCheckpointer()
        checkpointers.append(cp)
        return object(), cp

    monkeypatch.setattr("app.graph.build_production_graph", fake_build)

    cell_calls = []
    monkeypatch.setattr(
        bm, "run_one_cell",
        lambda graph, model, fixture, repeat, run_label: cell_calls.append((model, fixture["id"], repeat))
        or {"model": model, "fixture_id": fixture["id"], "repeat": repeat, "run_id": "r",
            "thread_id": "t", "error": None, "latency_ms": 1, "score": {"passed": True, "category": "answerable"},
            "cost_usd": None},
    )

    results = bm.run_sweep(["free/model-a", "free/model-b"], [_FIXTURE], 1, "test-run")

    assert len(build_calls) == 1  # built ONCE for 2 models x 1 fixture x 1 repeat = 2 cells
    assert checkpointers[0].conn.close_count == 1  # closed ONCE
    assert len(cell_calls) == 2
    assert len(results) == 2


# --- Finding B2: environment isolation ---

def test_isolate_benchmark_env_forces_safe_defaults(monkeypatch):
    monkeypatch.setenv("CRM_PROVIDER", "gohighlevel")  # simulate the dangerous ambient .env
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "real-chat")
    monkeypatch.setenv("TWILIO_WHATSAPP_SEND", "true")
    monkeypatch.setenv("BENCHMARK_DATABASE_URL", "postgresql://postgres:PASSWORD@127.0.0.1:5433/benchmark")
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:PASSWORD@real-prod-host:5432/postgres")

    bm.isolate_benchmark_env("2026-12-02")

    import os
    assert os.environ["CRM_PROVIDER"] == "supabase"
    assert "TELEGRAM_BOT_TOKEN" not in os.environ
    assert "TELEGRAM_CHAT_ID" not in os.environ
    assert os.environ["TWILIO_WHATSAPP_SEND"] == "false"
    assert os.environ["DEMO_NOW"] == "2026-12-02"
    assert os.environ["DATABASE_URL"] == "postgresql://postgres:PASSWORD@127.0.0.1:5433/benchmark"


def test_isolate_benchmark_env_refuses_missing_benchmark_url(monkeypatch):
    monkeypatch.delenv("BENCHMARK_DATABASE_URL", raising=False)
    import pytest
    with pytest.raises(RuntimeError, match="BENCHMARK_DATABASE_URL"):
        bm.isolate_benchmark_env("2026-12-02")


def test_isolate_benchmark_env_refuses_same_as_production(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:PASSWORD@real-prod-host:5432/postgres")
    monkeypatch.setenv("BENCHMARK_DATABASE_URL", "postgresql://postgres:PASSWORD@real-prod-host:5432/postgres")
    import pytest
    with pytest.raises(RuntimeError, match="identical"):
        bm.isolate_benchmark_env("2026-12-02")


# --- Open Question 5: resumability ---

def test_progress_roundtrip_skips_completed_cells(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "_RESULTS_DIR", tmp_path)
    bm.append_progress("run-a", {"model": "m1", "fixture_id": "msg-01", "repeat": 1})
    bm.append_progress("run-a", {"model": "m1", "fixture_id": "msg-01", "repeat": 2})

    completed = bm.load_completed_cells("run-a")
    assert completed == {("m1", "msg-01", 1), ("m1", "msg-01", 2)}


def test_progress_file_missing_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "_RESULTS_DIR", tmp_path)
    assert bm.load_completed_cells("never-run") == set()


def test_load_all_results_reads_jsonl(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "_RESULTS_DIR", tmp_path)
    bm.append_progress("run-b", {"model": "m1", "fixture_id": "msg-01", "repeat": 1, "error": None})
    rows = bm.load_all_results("run-b")
    assert len(rows) == 1
    assert rows[0]["model"] == "m1"
