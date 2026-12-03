"""Direct tests of _instrumented()'s duration timing - eng-review Problem
Statement fix. Before this fix, record_run_step wrote started_at/ended_at in
the same INSERT, so every duration was ~0ms by construction; these tests
would have passed just as happily against that bug (duration_ms simply
wasn't a parameter), which is exactly why a direct regression test matters
here rather than trusting the existing graph-integration tests to notice.
"""
from __future__ import annotations

import time

import pytest
from langgraph.errors import GraphBubbleUp

import app.repo as repo
from app.graph import _instrumented


def test_success_path_records_real_duration(monkeypatch):
    captured = {}
    monkeypatch.setattr(repo, "record_run_step", lambda **k: captured.update(k))

    def slow_node(state):
        time.sleep(0.05)
        return {"ok": True}

    wrapped = _instrumented("content", slow_node)
    result = wrapped({"run_id": "run-1"})

    assert result == {"ok": True}
    assert captured["duration_ms"] >= 30  # 50ms sleep, generous slack for timer jitter
    assert captured.get("error") is None


def test_exception_path_still_records_duration(monkeypatch):
    captured = {}
    monkeypatch.setattr(repo, "record_run_step", lambda **k: captured.update(k))

    def failing_node(state):
        time.sleep(0.05)
        raise RuntimeError("boom")

    wrapped = _instrumented("content", failing_node)
    with pytest.raises(RuntimeError):
        wrapped({"run_id": "run-1"})

    assert captured["duration_ms"] >= 30
    assert captured["error"] == "boom"
    assert captured["output_json"] is None


def test_graphbubbleup_records_nothing_and_propagates_untouched(monkeypatch):
    """interrupt() control flow - must propagate untouched, not be recorded as
    an error step (see app/graph.py's own comment on why).
    """
    calls = []
    monkeypatch.setattr(repo, "record_run_step", lambda **k: calls.append(k))

    def interrupting_node(state):
        raise GraphBubbleUp()

    wrapped = _instrumented("approval", interrupting_node)
    with pytest.raises(GraphBubbleUp):
        wrapped({"run_id": "run-1"})

    assert calls == []


def test_no_run_id_skips_recording_entirely(monkeypatch):
    calls = []
    monkeypatch.setattr(repo, "record_run_step", lambda **k: calls.append(k))

    wrapped = _instrumented("policy", lambda state: {"ok": True})
    result = wrapped({})  # no run_id key at all

    assert result == {"ok": True}
    assert calls == []


def test_record_run_step_failure_does_not_break_the_node(monkeypatch):
    def raising_record(**k):
        raise RuntimeError("db unavailable")
    monkeypatch.setattr(repo, "record_run_step", raising_record)

    wrapped = _instrumented("policy", lambda state: {"ok": True})
    result = wrapped({"run_id": "run-1"})
    assert result == {"ok": True}
