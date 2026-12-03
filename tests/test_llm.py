"""Direct tests of call_llm()'s own body - eng-review Decision D4. Every other
test in this suite monkeypatches call_llm() itself (see tests/test_nodes.py,
tests/test_graph_integration.py), so before this plan's cost-capture change,
call_llm()'s real HTTP-parsing logic had zero direct coverage. These tests
close that pre-existing gap and cover the new usage/cost extraction together,
per the REGRESSION RULE.
"""
from __future__ import annotations

import json

import httpx
import pytest

import app.llm as llm_module
import app.repo as repo
from app.llm import LLMError, LLMTimeout, call_llm


def _fake_post_returning(body: dict, status: int = 200):
    def fake_post(url, headers=None, json=None, timeout=None):
        request = httpx.Request("POST", url)
        return httpx.Response(status, json=body, request=request)
    return fake_post


def _openrouter_response(content: dict, usage: dict | None = None) -> dict:
    resp = {"choices": [{"message": {"content": json.dumps(content)}}]}
    if usage is not None:
        resp["usage"] = usage
    return resp


def test_fixture_timeout_sentinel_raises_without_network_call(monkeypatch):
    called = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: called.append(1))
    with pytest.raises(LLMTimeout):
        call_llm("sys", "FIXTURE_MODEL_TIMEOUT please")
    assert called == []


def test_missing_model_or_key_raises_llm_error(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(LLMError):
        call_llm("sys", "hello")


def test_success_with_cost_present_records_model_call(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = _openrouter_response(
        {"intent": "faq"},
        usage={"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0012},
    )
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))
    captured = {}
    monkeypatch.setattr(repo, "record_model_call", lambda **k: captured.update(k))

    result = call_llm("sys", "hello", run_id="run-1", node="intake")

    assert result == {"intent": "faq"}
    assert captured["run_id"] == "run-1"
    assert captured["node"] == "intake"
    assert captured["model"] == "free/model-a"
    assert captured["prompt_tokens"] == 100
    assert captured["completion_tokens"] == 20
    assert captured["cost_usd"] == 0.0012
    assert captured["ms"] >= 0
    assert captured["request_messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]


def test_success_with_usage_but_no_cost_field_defaults_to_none(monkeypatch):
    """Finding A2: OpenRouter does not guarantee a billed-cost field for every
    model. Direct indexing on a missing field would raise KeyError; this must
    not raise, and cost_usd must land as None, not 0 or a crash.
    """
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = _openrouter_response(
        {"intent": "faq"}, usage={"prompt_tokens": 50, "completion_tokens": 10},
    )
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))
    captured = {}
    monkeypatch.setattr(repo, "record_model_call", lambda **k: captured.update(k))

    result = call_llm("sys", "hello", run_id="run-1", node="intake")

    assert result == {"intent": "faq"}
    assert captured["cost_usd"] is None
    assert captured["prompt_tokens"] == 50


def test_success_with_no_usage_key_at_all_does_not_raise(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = _openrouter_response({"intent": "faq"}, usage=None)
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))
    captured = {}
    monkeypatch.setattr(repo, "record_model_call", lambda **k: captured.update(k))

    result = call_llm("sys", "hello", run_id="run-1", node="intake")

    assert result == {"intent": "faq"}
    assert captured["prompt_tokens"] is None
    assert captured["completion_tokens"] is None
    assert captured["cost_usd"] is None


def test_no_run_id_skips_recording_entirely(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = _openrouter_response({"intent": "faq"}, usage={"prompt_tokens": 1, "completion_tokens": 1})
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))
    calls = []
    monkeypatch.setattr(repo, "record_model_call", lambda **k: calls.append(k))

    result = call_llm("sys", "hello")  # no run_id

    assert result == {"intent": "faq"}
    assert calls == []


def test_record_model_call_failure_does_not_break_the_response(monkeypatch):
    """Observability must not break the run - same guarantee every other
    repo.record_* call site in this codebase already has.
    """
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = _openrouter_response({"intent": "faq"}, usage={"prompt_tokens": 1, "completion_tokens": 1})
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))

    def raising_record(**k):
        raise RuntimeError("db unavailable")
    monkeypatch.setattr(repo, "record_model_call", raising_record)

    result = call_llm("sys", "hello", run_id="run-1", node="intake")
    assert result == {"intent": "faq"}


def test_httpx_timeout_raises_llm_timeout(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")

    def raising_post(*a, **k):
        raise httpx.ReadTimeout("timed out")
    monkeypatch.setattr(httpx, "post", raising_post)

    with pytest.raises(LLMTimeout):
        call_llm("sys", "hello")


def test_httpx_http_error_raises_llm_error(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")

    def raising_post(url, headers=None, json=None, timeout=None):
        request = httpx.Request("POST", url)
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("500", request=request, response=response)
    monkeypatch.setattr(httpx, "post", raising_post)

    with pytest.raises(LLMError):
        call_llm("sys", "hello")


def test_non_json_content_raises_llm_error(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "free/model-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    body = {"choices": [{"message": {"content": "not json at all"}}]}
    monkeypatch.setattr(httpx, "post", _fake_post_returning(body))

    with pytest.raises(LLMError):
        call_llm("sys", "hello")
