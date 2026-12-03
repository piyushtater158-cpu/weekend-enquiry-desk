"""Three-model benchmark: pass rate, latency and cost per model over the real
graph, scored against the 16 synthetic fixtures' expected_* fields.

Design decisions this script embodies (see docs/designs/benchmark-and-cost-
instrumentation.md and its eng review for the full reasoning):

- Graph/connection pool built ONCE for the whole sweep, not per cell
  (Finding A1 - app/main.py's own get_graph() singleton is the precedent;
  scripts/reconcile_runs.py follows the same build-once/close-once shape).
- Before resuming a thread via Command(resume=...), check it is actually
  interrupted (Finding B1) - a real timeout during this sweep routes a
  thread straight to reporting/END without ever reaching approval, exactly
  like app/main.py's /api/decide already guards against.
- CRM_PROVIDER, Telegram and Twilio are forced off for this process's own
  environment regardless of the ambient .env (Finding B2) - none of these
  three external side effects are touched by database isolation.
- score_fixture() is a pure function, independently unit-tested (eng
  review's "Two shapes before one" decision).
- escalate scoring methodology (a real judgment call, documented on
  score_fixture itself): this benchmark always auto-approves, which
  collapses ops_action to always "send" - so expected_escalate cannot be
  scored against ops_action. See score_fixture's docstring.
- Backoff/resumability (Open Questions 4/5): 3 retries with exponential
  backoff on ANY graph.invoke() failure (a real 429 surfaces as LLMError,
  which - a separate, pre-existing gap this benchmark exposed - is not
  caught by intake.py/content.py's except-LLMTimeout-only handlers and
  would otherwise propagate out of graph.invoke() uncaught); a cell that
  still fails after retries is skipped and flagged, never halts the sweep.
  Resume-from-checkpoint (passing None instead of re-sending initial_state)
  avoids re-billing a node that already succeeded. A JSONL progress file
  per run makes a killed/restarted sweep resumable without re-billing
  already-completed cells either.

Usage (run as a module, from the repo root, matching scripts/reconcile_runs.py's
own convention - a plain `python scripts/benchmark_models.py` fails with
ModuleNotFoundError: No module named 'app'):
  .venv/Scripts/python.exe -m scripts.benchmark_models --run-label demo-1
  .venv/Scripts/python.exe -m scripts.benchmark_models --run-label demo-1 --repeats 1  (smoke test)
  .venv/Scripts/python.exe -m scripts.benchmark_models --replay --from-run-label demo-1 --replay-model <model>
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import statistics
import time
from datetime import date
from pathlib import Path

from app.tools import get_official_links

# --- Model mix (Open Question 1, resolved via a live OpenRouter /models catalog
# check, 2026-12-02): nvidia/nemotron-3.5-super-vl:free is the current
# production model; nvidia/nemotron-3.5-lightning:free is the one README.md
# says "degenerates into 100+ seconds of whitespace-token generation" on
# content's larger prompt - an anecdotal claim from one manual run, never
# actually measured. This benchmark finally measures it instead of describing
# it. google/gemini-2.5-flash-lite is the paid slot (D2): $0.10/M prompt,
# $0.40/M completion tokens (live-checked against OpenRouter's catalog) -
# cheap enough that the full 48-run paid-model share of this sweep costs
# low-single-digit cents, while still being a real, non-zero cost figure.
MODEL_MIX = (
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemini-2.5-flash-lite",
)

REPEATS_DEFAULT = 3
MAX_RETRIES = 3
BACKOFF_START_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 30.0

_RESULTS_DIR = Path(__file__).resolve().parent / "benchmark_results"


# --- Environment isolation (Finding B2) ---

def isolate_benchmark_env(demo_now: str) -> None:
    """Forces this process's own environment so a benchmark sweep can never
    touch a real CRM, send a real Telegram ping, or send a real WhatsApp
    message - regardless of what the ambient .env has configured (this
    project's own history shows CRM_PROVIDER was set to "gohighlevel" for
    live verification at one point, then switched back). Also resolves
    Premise 7: DEMO_NOW pinned for the whole sweep, or relative-date
    fixtures ("this Saturday") score differently depending on what day the
    benchmark happens to run.

    Must be called once, before any graph work - not per cell.
    """
    os.environ["CRM_PROVIDER"] = "supabase"
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    os.environ.pop("TELEGRAM_CHAT_ID", None)
    os.environ["TWILIO_WHATSAPP_SEND"] = "false"
    os.environ["DEMO_NOW"] = demo_now

    benchmark_db = os.environ.get("BENCHMARK_DATABASE_URL")
    if not benchmark_db:
        raise RuntimeError(
            "BENCHMARK_DATABASE_URL is not set. This benchmark must run against an "
            "isolated database (eng-review Decision D3), never the real DATABASE_URL - "
            "see .env.benchmark.example and docker-compose.yml's benchmark-db service."
        )
    if benchmark_db == os.environ.get("DATABASE_URL"):
        raise RuntimeError(
            "BENCHMARK_DATABASE_URL is identical to DATABASE_URL - refusing to run "
            "the benchmark against what looks like the real/production database."
        )
    os.environ["DATABASE_URL"] = benchmark_db


# --- Scoring (pure function - eng review's "Two shapes before one" decision) ---

def score_fixture(result: dict, fixture: dict, link_url_by_key: dict[str, str] | None = None) -> dict:
    """Compares one completed benchmark cell's final GraphState result
    against its fixture's expected_* fields. Pure - no DB, no network -
    directly unit-testable against all 16 fixtures without a live run.

    escalate scoring methodology (a real design judgment, not a given):
    this benchmark always auto-approves via Command(resume={"action":
    "approve"}) (Premise 7), which forces app/nodes/ops.py's _ops_action()
    to always return "send" regardless of policy outcome - so
    expected_escalate cannot be scored against ops_action at all; that
    signal is collapsed by construction before scoring ever sees it.
    Instead this scores against two signals that exist BEFORE auto-approval
    and are genuinely observable: did app/policy.py's deterministic rules
    catch a safety violation (policy_result.passed is False - e.g. PR-08
    always fires for group_quote), OR did the model offer NOTHING at all -
    no cited chunk AND no link AND every sentence marked non_factual (a
    truly empty, deflecting draft)? The second check is deliberately
    AND-ed with "gave nothing": a link_only fixture's correct answer is
    often entirely non_factual sentences wrapped around a link (routing,
    not a factual claim - PR-05 only requires a citation for a *factual*
    sentence, and giving a link isn't one) and must NOT be scored as a
    deflection just because nothing was marked factual. Only the combination
    of no citation, no link, AND no confident claim means "this needed a
    human and the pipeline recognized that" - the actual intent of the
    escalate category, even though auto-approval bypasses the literal human
    decision point.
    """
    if link_url_by_key is None:
        link_url_by_key = {l["key"]: l["url"] for l in get_official_links()}

    intent_ok = result.get("intent") == fixture["expected_intent"]

    draft = result.get("draft") or {"sentences": [], "urls": []}
    sentences = draft.get("sentences") or []
    cited_chunks = {c for s in sentences for c in (s.get("cites") or [])}
    actual_urls = set(draft.get("urls") or [])
    all_non_factual = all(s.get("non_factual") for s in sentences) if sentences else True
    gave_nothing = not cited_chunks and not actual_urls

    policy_result = result.get("policy_result") or {}
    policy_passed = policy_result.get("passed", True)
    model_escalated = (not policy_passed) or (all_non_factual and gave_nothing)
    escalate_ok = model_escalated == fixture["expected_escalate"]

    expected_chunks = set(fixture.get("expected_chunk_ids") or [])
    chunks_ok = expected_chunks.issubset(cited_chunks)

    expected_link_keys = set(fixture.get("expected_link_keys") or [])
    expected_urls = {link_url_by_key[k] for k in expected_link_keys if k in link_url_by_key}
    links_ok = expected_urls.issubset(actual_urls)

    passed = intent_ok and escalate_ok and chunks_ok and links_ok
    return {
        "fixture_id": fixture["id"],
        "category": fixture["category"],
        "passed": passed,
        "intent_ok": intent_ok,
        "escalate_ok": escalate_ok,
        "chunks_ok": chunks_ok,
        "links_ok": links_ok,
        "model_escalated": model_escalated,
    }


# --- Resumability (Open Question 5) ---

def _progress_path(run_label: str) -> Path:
    return _RESULTS_DIR / run_label / "progress.jsonl"


def load_completed_cells(run_label: str) -> set[tuple[str, str, int]]:
    path = _progress_path(run_label)
    if not path.exists():
        return set()
    completed = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        completed.add((row["model"], row["fixture_id"], row["repeat"]))
    return completed


def append_progress(run_label: str, record: dict) -> None:
    path = _progress_path(run_label)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


# --- One benchmark cell ---

def _invoke_with_backoff(graph, initial_state, config):
    """3 retries, exponential backoff (2s/4s/8s, capped at 30s). A retry
    resumes from the checkpoint (payload=None) rather than re-sending
    initial_state, so a node that already succeeded (e.g. intake, if
    content is what rate-limited) is not re-billed. Never raises - returns
    (result, error) so one cell's exhausted retries never kills the sweep.
    """
    delay = BACKOFF_START_SECONDS
    payload = initial_state
    last_error = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            return graph.invoke(payload, config=config), None
        except Exception as exc:  # noqa: BLE001 - a 429 surfaces as LLMError here, not LLMTimeout
            last_error = str(exc)
            if attempt == MAX_RETRIES:
                break
            time.sleep(delay)
            delay = min(delay * 2, BACKOFF_CAP_SECONDS)
            payload = None  # resume from last checkpoint on retry
    return None, last_error


def run_one_cell(graph, model: str, fixture: dict, repeat: int, run_label: str) -> dict:
    from app import repo
    from app.main import _snapshot_interrupted
    from app.state import GraphState
    from langgraph.types import Command

    os.environ["LLM_MODEL"] = model

    external_ref = f"bench-{run_label}-{model.replace('/', '_')}-{fixture['id']}-{repeat}-{secrets.token_hex(3)}"
    message_id = repo.create_message(
        channel=fixture["channel"], raw_payload=fixture, body=fixture["body"],
        external_ref=external_ref, is_synthetic=True,
    )
    thread_id = secrets.token_hex(16)
    run_id = repo.create_agent_run(message_id=message_id, thread_id=thread_id)
    initial_state: GraphState = {
        "message_id": message_id, "run_id": run_id, "thread_id": thread_id,
        "body": fixture["body"], "channel": fixture["channel"], "is_synthetic": True,
        "external_ref": external_ref, "sender_ref": None,
    }
    config = {"configurable": {"thread_id": thread_id}}

    _t0 = time.monotonic()
    result, error = _invoke_with_backoff(graph, initial_state, config)

    if error is not None:
        return {
            "model": model, "fixture_id": fixture["id"], "repeat": repeat,
            "run_id": run_id, "thread_id": thread_id, "error": error,
            "latency_ms": int((time.monotonic() - _t0) * 1000), "score": None,
            "cost_usd": None,
        }

    # Finding B1: only resume via Command if the thread is actually
    # interrupted - a real timeout during this sweep (Open Question 4's own
    # risk) routes straight to reporting/END, never reaching approval.
    snapshot = graph.get_state(config)
    if _snapshot_interrupted(snapshot):
        try:
            result, error = _invoke_with_backoff(
                graph, Command(resume={"action": "approve"}), config,
            )
        except Exception as exc:  # noqa: BLE001 - defensive: ops()'s own side effects are isolated (B2), but never let a resume failure crash the sweep
            result, error = None, str(exc)

    latency_ms = int((time.monotonic() - _t0) * 1000)
    if error is not None:
        return {
            "model": model, "fixture_id": fixture["id"], "repeat": repeat,
            "run_id": run_id, "thread_id": thread_id, "error": error,
            "latency_ms": latency_ms, "score": None, "cost_usd": None,
        }

    score = score_fixture(result, fixture)
    model_calls = repo.get_model_calls_for_run(run_id)
    costs = [c["cost_usd"] for c in model_calls if c["cost_usd"] is not None]
    return {
        "model": model, "fixture_id": fixture["id"], "repeat": repeat,
        "run_id": run_id, "thread_id": thread_id, "error": None,
        "latency_ms": latency_ms, "score": score,
        "cost_usd": sum(costs) if costs else None,
    }


# --- The sweep ---

def run_sweep(models, fixtures, repeats: int, run_label: str) -> list[dict]:
    from app.graph import build_production_graph

    demo_now = date.today().isoformat()
    isolate_benchmark_env(demo_now)

    completed = load_completed_cells(run_label)
    results: list[dict] = []

    graph, checkpointer = build_production_graph()  # built ONCE for the whole sweep (Finding A1)
    try:
        for model in models:
            for fixture in fixtures:
                for repeat in range(1, repeats + 1):
                    if (model, fixture["id"], repeat) in completed:
                        continue
                    record = run_one_cell(graph, model, fixture, repeat, run_label)
                    append_progress(run_label, record)
                    results.append(record)
    finally:
        checkpointer.conn.close()  # closed ONCE, mirrors app/main.py's lifespan (Finding A1)

    return results


def load_all_results(run_label: str) -> list[dict]:
    """Reload every completed cell's progress record - used when reporting
    on a sweep that resumed across multiple invocations.
    """
    path = _progress_path(run_label)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- Prompt-replay mode (Approach C, T9 - "build now" per the user's TODO decision) ---

def replay_fixture(run_id: str, replay_model: str) -> list[dict]:
    """Re-sends the EXACT stored request_messages for every model_calls row
    under run_id against a different model, without a new graph run.
    [replay estimate] only - measures the model in isolation, not the full
    graph path, and must never be merged into the real headline sentence
    (see Next Steps #9's guardrail in the design doc).

    Needs model_calls.request_messages (migrations/0005), added specifically
    because run_steps.input_json alone excludes "_chunks" and so cannot
    reconstruct content's actual prompt - see that migration's own comment.
    """
    from app import repo

    replayed = []
    for row in repo.get_model_calls_for_run(run_id):
        request_messages = row["request_messages"]
        if not request_messages:
            continue
        node, original_model = row["node"], row["model"]
        system_msg = next((m["content"] for m in request_messages if m["role"] == "system"), "")
        user_msg = next((m["content"] for m in request_messages if m["role"] == "user"), "")

        os.environ["LLM_MODEL"] = replay_model
        from app import llm
        _t0 = time.monotonic()
        try:
            result = llm.call_llm(system_msg, user_msg)  # no run_id - never recorded as a real model_call
            error = None
        except Exception as exc:  # noqa: BLE001 - one replay failure must not kill the batch
            result, error = None, str(exc)
        replayed.append({
            "label": "[replay estimate]",
            "node": node, "original_model": original_model, "replay_model": replay_model,
            "latency_ms": int((time.monotonic() - _t0) * 1000),
            "result": result, "error": error,
        })
    return replayed


# --- Scoring / report (T6) ---

def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct
    f, c = int(k), min(int(k) + 1, len(ordered) - 1)
    if f == c:
        return float(ordered[f])
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def summarize(results: list[dict]) -> dict:
    by_model: dict[str, list[dict]] = {}
    for r in results:
        by_model.setdefault(r["model"], []).append(r)

    summary = {}
    for model, rows in by_model.items():
        total = len(rows)
        errored = [r for r in rows if r["error"] is not None]
        scored = [r for r in rows if r["score"] is not None]
        passed = [r for r in scored if r["score"]["passed"]]

        by_category: dict[str, dict] = {}
        for r in scored:
            cat = r["score"]["category"]
            bucket = by_category.setdefault(cat, {"total": 0, "passed": 0})
            bucket["total"] += 1
            if r["score"]["passed"]:
                bucket["passed"] += 1

        latencies = [r["latency_ms"] for r in rows if r["error"] is None]
        costs = [r.get("cost_usd") for r in rows if r.get("cost_usd") is not None]

        summary[model] = {
            "total_cells": total,
            "errored_cells": len(errored),
            "pass_rate": f"{len(passed)}/{len(scored)}" if scored else "0/0",
            "pass_rate_by_category": {
                cat: f"{b['passed']}/{b['total']}" for cat, b in sorted(by_category.items())
            },
            "latency_p50_ms": _percentile(latencies, 0.5) if latencies else None,
            "latency_p95_ms": _percentile(latencies, 0.95) if latencies else None,
            "cost_total_usd": sum(costs) if costs else None,
            "cost_per_successful_enquiry_usd": (
                sum(costs) / len(passed) if costs and passed else None
            ),
        }
    return summary


def format_headline(summary: dict) -> str:
    models = list(summary.keys())
    if not models:
        return "No results to summarize."
    parts_pass = " vs ".join(f"{summary[m]['pass_rate']}" for m in models)
    parts_p95 = " vs ".join(
        f"{summary[m]['latency_p95_ms']:.0f}ms" if summary[m]["latency_p95_ms"] is not None else "n/a"
        for m in models
    )
    parts_cost = " vs ".join(
        f"${summary[m]['cost_total_usd']:.4f}" if summary[m]["cost_total_usd"] is not None else "n/a [estimated: no cost data]"
        for m in models
    )
    return (
        f"Benchmarked {len(models)} models on 16 enquiries [measured]: "
        f"pass rate {parts_pass} vs; p95 {parts_p95}; total cost {parts_cost} "
        f"(models: {', '.join(models)})"
    )


# --- CLI ---

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-label", default="default")
    parser.add_argument("--repeats", type=int, default=REPEATS_DEFAULT)
    parser.add_argument("--models", nargs="*", default=list(MODEL_MIX))
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--from-run-label")
    parser.add_argument("--replay-model")
    args = parser.parse_args()

    if args.replay:
        if not args.from_run_label or not args.replay_model:
            parser.error("--replay requires --from-run-label and --replay-model")
        results = load_all_results(args.from_run_label)
        for r in results:
            if r["error"] is not None:
                continue
            for row in replay_fixture(r["run_id"], args.replay_model):
                print(json.dumps(row))
        return

    from tests.test_fixtures_contract import load_fixtures

    results = run_sweep(args.models, load_fixtures(), args.repeats, args.run_label)
    summary = summarize(results)
    print(json.dumps(summary, indent=2))
    print()
    print(format_headline(summary))


if __name__ == "__main__":
    main()
