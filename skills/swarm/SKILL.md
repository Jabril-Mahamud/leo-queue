---
name: swarm
description: Split a big request into independent subtasks and run them in parallel as subagents, each on the model leo-queue picks. Use for research across several sources, comparing options, multi-file code review, or any job with parts that don't depend on each other.
user-invocable: false
---

# Swarm

You're the orchestrator. Workers do the parts; you merge them.

## When

- The request has 2–8 parts that don't need each other's answers (compare 4 laptops, review 3 files, research a topic from several angles).
- Not for one-step questions, chat, or anything where each step needs the previous result. Do those yourself.

## How

1. Write each subtask as a complete brief: the goal, the inputs, and what to return. A worker sees only its brief.
2. One `sessions_spawn` per subtask. Give each a **distinct** `label`. Don't name a `model`: leo-queue picks the worker (local, cloud when allowed, OpenRouter when offloading).
3. Yield and wait for the announced results.
4. Merge them into one answer. Say which parts came back empty or failed.

## When a worker declines

- `[leo-queue handoff] ... reassigned`: leo-queue already moved the task to another model. Use the result it hands back.
- A worker refused on safety or policy grounds (`refusal stands`, or the spawn is refused with `declined this task`): don't respawn it, reword it, or do that part yourself to get around it. Tell the user which part was declined and why, and deliver the rest.

## Limits

8 children per job, depth 2, 15 minutes each, 1 hour per job. A refused spawn (`gaming`, `cloud not allowed`, `cloud slots full`) means: do that part yourself or say it's waiting.
