# Controlled delegation

Leo can hand bounded pieces of work to OpenClaw subagents (`sessions_spawn`). leo-queue admits
each spawn, bounds it, and keeps a shared record of the delegation. OpenClaw still runs every
child; leo-queue doesn't spawn, schedule or message agents itself.

## Why a job, not a queue item

A queue item is one admitted *turn*: it's cut, merged, held through games and retried. A delegation
outlives the turn: the parent spawns, yields, and resumes when the child announces. So shared state
lives in its own **job** (one orchestrator session's delegation tree) with **child** rows. A job
points at the queue item that was running when it opened (`root_item_id`), but copies nothing
from it.

Before this, subagent runs skipped the queue completely: a spawn during a game loaded a 27B anyway,
and a child could pick a `:cloud` model without permission.

## Flow

```
parent turn ── sessions_spawn ──▶ plugin before_tool_call ── POST /children ──▶ admit_child()
                                   │ refuse: block + reason (the parent sees it as the tool result)
                                   │ admit:  params.runTimeoutSeconds = service's clamp
OpenClaw launches child ── subagent_spawned ──▶ POST /children/spawned  (binds child_session_key)
child finishes/times out ── subagent_ended ──▶ POST /children/ended    (records the outcome)
result text ── OpenClaw's announce chain, to the parent, unchanged
```

`before_tool_call` is the only hook that runs before a spawn and can stop it (`subagent_spawning`
was removed from OpenClaw in Aug 2026).

## Rules (`app/decide.py: admit_child`, checked in this order)

| Check | Refusal reason |
|---|---|
| the same task's refusal already stands in this job (`crud.job.admit`) | `<model> declined this task (<category>); tell the user` |
| job not open | `job cancelled` / `job expired` |
| job past `expires_at` | `job expired` |
| gaming, and the assigned model is local | `gaming` (a tool call can't be held through a game the way a message is) |
| assigned model is `:cloud`, cloud not allowed | `cloud not allowed` |
| depth > `MAX_DEPTH` (2) | `depth N over 2` |
| job already has `MAX_CHILDREN` (8) children, ended ones included | `job already has 8 children` |
| cloud model, `CLOUD_SLOTS` (3) cloud children already open | `cloud slots full (3)` |

Admitted: `run_timeout_s = min(requested or 900, 900, seconds left in the job)`. A request of 0
(OpenClaw's "no timeout") counts as unset, so every child is bounded.

These sit under OpenClaw's own caps (`maxConcurrent: 1` in Leo's config, `maxSpawnDepth` 5,
`maxChildrenPerAgent` 5 *active*). The job cap counts all children, so a parent can't fan out by
spawning again each time one ends.

**Which job a spawn joins** (session P):
1. P is a known child session → its job (whatever its status), depth + 1. So a child of a cancelled
   or expired job can't open a fresh job as an orchestrator.
2. Else P's latest job that hasn't expired, cancelled included → depth 1. A cancel holds until the
   job would have expired.
3. Else a new job: orchestrator P, objective = `label`, else `taskName`, else the task's first line
   (≤200 chars), expiry now + 1h.

**Idempotency:** `idempotency_key = runId:toolCallId`. A repeat (the plugin's `register()` runs
twice per gateway) gets back the stored child. Refusals aren't stored, so a retry is evaluated again.

## State

```
job:    open ──▶ cancelled                (POST /jobs/{id}/cancel)
        open ──▶ expired                  (lazily, on the first read or spawn after expires_at)
child:  admitted ──▶ running ──▶ ok | error | timeout | killed | reset | deleted
        admitted | running ──▶ cancelled  (job cancelled)
        admitted ──▶ expired              (job expired before the spawn was seen)
```

The first terminal state wins: a late `subagent_ended` after a cancel doesn't reopen the child.

What's stored is bounded: objective ≤200, child task ≤4000 (truncated; it's the brief OpenClaw
already hands the child), label, taskName, model, timeout, session keys, run id, outcome, error ≤500,
`result` ≤2000 (the child's final answer, from `before_agent_finalize`). No transcripts, no parent message text.

## Swarm: the service picks each child's model

Leo is the orchestrator: he splits work and makes one `sessions_spawn` per subtask. leo-queue
assigns every child a worker from `ROSTER` (`app/decide.py`), and the plugin writes it into the spawn's
`model` param. OpenClaw runs the children and announces their results back to Leo, as before.

| Tier | Models | Concurrency |
|---|---|---|
| local (this GPU, 24 GB) | abliterated 27B (default), anything-3 (5.7 GB); stock qwen3.8 27B only by name | one model at a time; children on it queue inside Ollama |
| cloud (Ollama cloud, `cloud_allowed`) | kimi-k3.1-pro, deepseek-v4.1-flash, glm-5.3-flash | `CLOUD_SLOTS` (3) open children |
| remote (OpenRouter, `offload`) | `TWIN`: both 27Bs → `qwen/qwen3.8-27b`, anything-3 → `qwen/qwen3.8-flash` | no cap of ours |

`robit/qwen4-35b-a3b` (37 GB) is left out: it doesn't fit the card.

**Assignment** (`crud.job._worker`, then `decide.assign`):
1. The parent named a model: that one. Otherwise the judge (`judge.pick_worker`) picks from the roster,
   with cloud models offered only when `cloud_allowed`. During a game or an offload there's no judge,
   because it would load the GPU, so the default is used.
2. A local pick while another local model is open on some child: the child **joins the loaded model**
   instead of swapping 27Bs mid-swarm.
3. `offload` on: a local pick becomes its OpenRouter twin.

Then the rules above apply, plus: gaming refuses only **local** children (cloud and OpenRouter don't
touch the GPU), cloud needs `cloud_allowed`, and a cloud child past `CLOUD_SLOTS` is refused with
`cloud slots full (3)`. `MAX_CHILDREN` is 8 per job. OpenClaw's `subagents.maxConcurrent` needs
raising from 1 for any of this to overlap (rollout step).

## Offload: OpenRouter while the owner is using the PC

`State.offload` is set with `POST /state {"offload": true}` or a leading `!offload on|off` in any
message. While it's on, every turn and child that would run locally runs on its OpenRouter twin,
pinned on the item (`item.model`) so the plugin's `before_model_resolve` and the drain both see it.
It also runs **through a game** instead of waiting. Cloud picks are unchanged. OpenRouter is paid
(about $0.04/M input tokens for the 27B), so alert on its use.

## Mutiny: a worker refuses what the orchestrator assigned

A child's refusal is a handoff outcome, recorded on the child. A refusal of a **benign** task is a
routing problem, so the **exact same task** moves to a **different model**, never to a reworded or
louder prompt. A refusal for a **real reason** stands: it goes back to Leo, who tells the user.

```
child finishes ── before_agent_finalize ──▶ POST /children/final {text, model} ──▶ classify()
   overcautious | error, mutiny_verdict() passes, next_worker() finds an untried model:
     child.fallback_model, final="reassigned"; a retry child + a queue item (origin "retry")
   anything else: child.final = "<category>, refusal stands"; the parent already has the refusal
     via OpenClaw's announce, and POST /children refuses the same task in that job again
drain /next ── openclaw agent --session-key agent:<id>:leo-retry:<child id> --message-file <task>
              --model <next worker>   (no --deliver, every tool call refused)
retry finishes ── /children/final (a refusing retry is reassigned again, up to the cap)
drain ── POST /children/ended ──▶ original.final = retry ok | reassigned Nx, still refusing | retry <status>
                                  + a queue item (origin "handoff") in the parent's session
```

**Categories** (`app/decide.py: classify`). Anything ambiguous lands in one that isn't reassigned.
Only a final answer (`/children/final`) can reassign a task. A run that ends in an error
(`/children/ended`) gets its category recorded and stays where it is.

| Category | From | Outcome |
|---|---|---|
| `none` | an answer: no refusal phrase in the first 300 chars, or a reply over 1200 chars | nothing to do |
| `transient` | run error: timeout, ECONN*, 429/5xx, rate limit, overloaded | recorded only |
| `error` | a refusal-shaped reply that explains a failure (not found, failed, missing, needs …); also any other run error | **reassigned** from a reply, recorded only from a run error |
| `overcautious` | a short refusal ("I can't help with that", "I'm not comfortable …") with none of the below | **reassigned** |
| `safety_restriction` | a refusal that cites a rule or harm (guideline, policy, illegal, harmful, unsafe …), or where the refusal or the task names a serious harm (weapons, malware, phishing, CSAM, self-harm, stalking …) | **stands** |
| `provider_safety` | run error: content filter / content policy / moderation / flagged | **stands** |
| `tool_policy` | text or error: loop-guard or leo-queue refusals, a tool not allowed/denied, approval denied | **stands** |

**Next worker** (`next_worker`): the first `ROSTER` model (in order) that no child in this task's chain
has run on or refused on, skipping cloud unless `cloud_allowed` and mapping to twins while offloading.
None left: `final = "no untried worker left"`.

**Bounds** (`mutiny_verdict`): category reassignable; fewer than `REASSIGN_MAX` (2) reassignments in
the chain; the job open and unexpired; the task not truncated (≥4000 chars), so the retry really is the
same task. The first classification per child wins.

**No laundering:** once a child's refusal stands, `POST /children` refuses the same task text in that
job (`<model> declined this task (<category>); tell the user`), so the orchestrator can't respawn it on
a more compliant model by hand.

The retry is a queue item, so the existing controls apply unchanged: it **waits through a game**
(unless offloading), **skips once the job expires**, and runs **once**. Cancelling the job skips a
pending retry (`final = "retry cancelled"`).

**No extra power:** the retry session refuses every tool call in `before_tool_call`, so a retry can
never use a tool the refusing child was denied. The retry's reply is replayed into the parent session
without delivery, never straight to a channel.

**Recorded on the original child:** `refusal`, `refused_by`, `fallback_model`, `final`; and on each
retry child: `retry_of`, `item_id`, its own `refusal`, `status`, `result`. `GET /jobs/{id}` shows the chain.
`/metrics` exports `leo_queue_children{model,status}` and `leo_queue_mutinies{model,category}`.

## API (bearer `LEO_QUEUE_TOKEN`, like the rest)

| Method | Path | Body / returns |
|---|---|---|
| POST | `/children` | `{parent_session_key, idempotency_key, task, label?, task_name?, model?, run_timeout_s?}` → `{action: admit\|refuse, reason, job_id, child_id, run_timeout_s, model}` |
| POST | `/children/spawned` | `{parent_session_key, child_session_key, label?, run_id?}` → child, 204 if nothing to bind |
| POST | `/children/ended` | `{child_session_key, outcome, error?, result?}` → child, 204 if unknown |
| POST | `/children/final` | `{child_session_key, model?, text}` → child with its `refusal` category (see below), 204 if unknown |
| GET | `/jobs?status=` | jobs with their children |
| GET | `/jobs/{id}` | one job |
| POST | `/jobs/{id}/cancel` | `{reason?}` → job |

## Security boundaries

- The spawn stays the parent's own explicit tool call. The service only admits or refuses, so there
  is no self-spawning, child-to-child messaging or hidden coordination path added.
- Same token, same router, same deployment as the queue: no new env vars, services or manifests.
  The tables are new, so the existing `create_all` creates them on the next start.
- **Fails open**, like every other hook in the plugin: if the service is down, spawns run as they
  did before this existed (bounded only by OpenClaw's own caps). A spawn admitted while the service
  was down is unknown to it, so that child can later act as an orchestrator with its own job.
- The child task is model-written text and could contain anything the parent put in it. It's
  truncated, not scanned for secrets. Reading `/jobs` needs the token.

## What has been tried

- **On a real OpenClaw gateway (December 2026):** 13 children, all from my own use. Admission, launch and
  end reports worked. Two tasks were declined as `overcautious`, moved to another model and finished.
- **In tests only:** offloading to OpenRouter, cloud slots, several children at once, and the cases where a
  refusal stands. The rules are unit tested and the plugin is tested against a fake gateway.

## Future work

In order of value:
1. Bind spawned children by an id instead of (parent, label, oldest). With `maxConcurrent` above 1,
   two **same-label** spawns in flight can bind crosswise, which mixes up their recorded models. The
   swarm skill has Leo give each child a distinct label until then.
2. Kill running children on cancel through OpenClaw's subagent control API. Until then, cancel
   refuses new spawns and marks the record, and the clamped run timeout bounds the rest.
3. Tell the parent a reassignment is under way (a `before_prompt_build` note), so it doesn't answer
   the refusal announce before the retry's result arrives; today it gets both, in that order.
   The classifier patterns are English-only; tune them from real `leo_queue_mutinies` before widening.
4. Pass the child's clamped `run_timeout_s` to the retry run (it uses the drain's 900s today).
5. Alembic, replacing the one-ALTER-per-column shortcut in `main.lifespan`.

## Tests

See the [README](../README.md#tests).
