-- run_steps.duration_ms: real per-node wall-clock time, replacing the ~0ms
-- artifact of writing started_at/ended_at in the same INSERT (eng-review Problem
-- Statement finding - app/graph.py's _instrumented() imported `time` and never
-- called it). Nullable: existing rows from before this migration have no
-- duration recorded, and that is correct, not a gap to backfill.

alter table run_steps add column if not exists duration_ms integer;
