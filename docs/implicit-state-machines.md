# Implicit state machines in the Weekend Enquiry Desk

None of these are modeled as a formal FSM class or enum anywhere - each is a text column, a
GraphState key, or a derived boolean, with transitions scattered across the nodes/endpoints that
happen to touch it. Documented here so the next person (or agent) doesn't have to reconstruct this
from six files.

## 1. `leads.status` (the headline one)

Column: `migrations/0001_schema.sql:42`, default `'new'`.

```
new (default, set at create_lead in intake.py)
  │
  ├─[notify_node.py:16]──► awaiting_human
  │                           │
  │                           ├─[ops.py:108]──► dismissed            (terminal)
  │                           ├─[ops.py:112]──► escalated            (terminal)
  │                           ├─[ops.py:139, intent==group_quote]──► awaiting_ops_quote  (terminal)
  │                           └─[ops.py:139, else]──► approved_logged (terminal)
  │
  └─[intake.py:49, on LLMTimeout]──► escalated                        (terminal, skips the rest)
```

**Finding: `"drafted"` is a phantom state.** `app/main.py:199` and `app/main.py:642` both check
`lead_status in ("new", "drafted", "awaiting_human")`, but no code anywhere calls
`update_lead_status(status="drafted")` - confirmed via grep across `app/`. Either a state from an
earlier design that `notify_node`'s `awaiting_human` superseded, or a value someone meant to wire
up and never did. Harmless today only because `"new"` and `"awaiting_human"` already cover every
real transition into that check; worth deleting or wiring up, not leaving ambiguous.

## 2. `run_status` (per-run, lives in `GraphState` + `agent_runs.status`)

Not the same values at every point - `GraphState`'s `run_status` is more granular than what
actually lands in `agent_runs.status`.

```
GraphState.run_status: running ──► {error (intake/content LLMTimeout, routes straight to
                                            reporting - app/graph.py:91,95)
                                     | done (ops: dismiss/escalate/successful send)
                                     | partial (ops: CRM sync failed OR WhatsApp send failed,
                                                      after the decision already stands)}
                           │
                           ▼ [reporting.py:39]
agent_runs.status:  running ──► {error | done | partial | superseded (app/main.py:515, on rerun)}
```

`reporting.py:39`'s `final_status = "error" if run_status == "error" else run_status` is itself a
tiny second-order state collapse - everything that isn't an explicit error passes through
unchanged, so `agent_runs.status` can never actually be "running" once `reporting` has run
(reporting is the terminal node on every path, including error paths).

## 3. Policy recheck combinatorics (`policy_node.py`'s real state is 3 booleans, not 1 field)

`next_step` is the GraphState key, but it's derived from a combination of `is_recheck`,
`repair_attempted`, and `policy.passed` - none of which alone determines it:

| `is_recheck` | `repair_attempted` | `policy.passed` | → `next_step` | Meaning |
|---|---|---|---|---|
| False | False | True | `approval` | First draft passes, park for human |
| False | False | False | `repair` | First failure, one retry allowed |
| False | True | True | `approval` | Repaired draft passes, park for human |
| False | True | False | `approval` | Repair exhausted, still park (human override, never auto-escalate) |
| True | — | True | `ops` | Edited draft passes recheck, straight through, no 2nd interrupt |
| True | — | False | `escalate` | Edited draft fails recheck, no override available |

`graph.py`'s `_route_after_policy` (lines 89-97) then maps `next_step` → the actual node edge
(`repair`→content, `approval`→notify→approval, else→ops). The comment there ("escalate... is only
set on a failed edit recheck... Both skip a second human interrupt") is the only place this is
written down in prose; the table above is the first place it's written down completely.

## 4. The approval interrupt itself - a state that isn't a column at all

Whether a thread is "parked waiting for a human" is never stored anywhere. It's derived live from
the LangGraph checkpoint on every read:

```python
# app/main.py:168-176
def _snapshot_interrupted(snapshot) -> bool:
    ...checks snapshot.tasks[*].interrupts...
```

`app/main.py:310-343`'s `/api/decide` calls this before honoring `Command(resume=...)`, specifically
to reject a double-click or a stale-tab replay (409). `app/main.py:179-199`'s `_show_draft_slot`
combines this *derived* state with `run_status` and `lead_status` into a third, UI-facing implicit
state (see its own docstring for a real historical bug this combination already caused -
`finish_agent_run` touching a lead before it had been decided). Three different "is this thread
actionable" computations, over three different data sources (LangGraph checkpoint, `agent_runs`,
`leads`), none of which is a single source of truth by itself.

## 5. `crm_sync.status` and `channel_deliveries.status` - per-attempt, not per-lead

Both are append-only (`attempts` counter, one row per attempt - `migrations/0001:117-121`,
`migrations/0003`), so "the CRM status of this lead" is actually "the most recent row for this
lead_id", not a column you can read directly. `repo.list_queue()` (`app/repo.py:247-325`) already
has to do this via `order by ... desc limit 1`-style logic in its join.

- `crm_sync.status`: comment says `pending | synced | failed` (`migrations/0001:117`), but
  `record_crm_sync` (`app/repo.py:152-159`) only ever inserts `"synced"` or `"failed"` - `"pending"`
  is documented but never written. A second phantom state, smaller than `"drafted"` but the same
  shape of bug: a value someone wrote into a comment and never wired up.
- `channel_deliveries.status`: `synced | failed | skipped`, all three actually used
  (`app/twilio_whatsapp.py:64,68,74,87,93`).

## 6. Webhook accept/reject (not stored as a state at all, but behaves like one)

```
incoming webhook
  ├─[bad X-Desk-Secret]────────────────► rejected (401, not logged to DB)
  ├─[malformed body]───────────────────► rejected_events row (app/repo.py:201-206)
  ├─[external_ref already seen]────────► rejected_events row (dedup)
  └─[accepted]──────────────────────────► messages row created, graph run starts
```

`messages.external_ref`'s `unique` constraint (`migrations/0001:29`) is what actually enforces the
dedup transition - `is_duplicate_external_ref` (`app/repo.py:209-212`) is a pre-check for a nicer
error message, not the real guard.

## Why this matters for the benchmark work (T5)

Two of these implicit machines are exactly what the eng review's Findings B1 and A1 were about:
#4 (interrupt state) is why the benchmark runner must check `_snapshot_interrupted()`-equivalent
before resuming, and #2 (`run_status` → `agent_runs.status` collapse) is why a real timeout during
the 144-run sweep routes a thread to "error" terminal state without ever reaching #4's interrupted
state at all. The two phantom states (#1's `"drafted"`, #5's `"pending"`) are unrelated to T1/T3/T5
but worth a follow-up cleanup PR - dead states in a status column are exactly the kind of thing that
quietly breaks a future migration or a new reader that takes the schema comment at face value.
