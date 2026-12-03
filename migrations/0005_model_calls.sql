-- Real token usage and cost per LLM call. Mirrors tool_calls' shape (one row
-- per attempt, run_id + ms + error) with model-specific columns instead of
-- args_json/result_json. Written by app/llm.py's call_llm(), the single LLM
-- call site - see eng-review Finding A2: usage/cost fields are read
-- defensively there, so cost_usd stays NULL (never a crash) on a model that
-- doesn't report a billed cost.
--
-- request_messages: the exact {system, user} messages array sent to the
-- model. Needed for scripts/benchmark_models.py's prompt-replay mode
-- (Approach C) - run_steps.input_json alone is NOT enough to replay a
-- content-node prompt, because app/graph.py's _instrumented() excludes any
-- state key starting with "_" from that snapshot, and content's actual
-- corpus chunks live in the "_chunks" key. Without this column, a "replay
-- the exact prompt" feature would silently replay an incomplete prompt.

create table if not exists model_calls (
    id                uuid primary key default gen_random_uuid(),
    run_id            uuid not null references agent_runs(id),
    node              text not null,
    model             text not null,
    prompt_tokens     integer,
    completion_tokens integer,
    cost_usd          numeric,
    ms                integer,
    request_messages  jsonb,
    error             text
);

create index if not exists idx_model_calls_run on model_calls(run_id);

-- Deny-all RLS (migrations/0002's convention, applied inline for a table
-- added after that migration - see migrations/0003's own precedent).
alter table model_calls enable row level security;
revoke all on model_calls from anon, authenticated;
