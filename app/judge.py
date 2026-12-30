"""Port of model-router's judge: the model Ollama already has loaded picks easy or hard.

Judging on the loaded model costs no swap; only a real switch reloads (the two 27Bs
don't fit together). Nothing of Leo's loaded: judge on the default, the model the
turn would load anyway.
"""

import json
import logging
import os

import httpx

from app.decide import DEFAULT_MODEL, HARD_MODEL, ROSTER, USES

log = logging.getLogger(__name__)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama.ai.svc:11434")
# Both must match openclaw.json's params, or Ollama reloads the model to judge
NUM_CTX = 65536
USE_MMAP = False
TIMEOUT = 5  # Ollama queues requests: a judge stuck behind a busy model fails open
COLD_TIMEOUT = 90  # a cold 27B load took 7-66s on this host

# A turn's judge picks a difficulty label, not a model, so it still has two choices when both
# labels run on one model; cloud only runs when a message names it (!model kimi).
DIFFICULTY = {d: USES[d] for d in ("normal", "hard")}
# The only judges: NUM_CTX above is theirs, any other loaded model would reload
JUDGES = {DEFAULT_MODEL, HARD_MODEL}


def prompt_for(models: dict[str, str]) -> str:
    return (
        "You route a user's request to the best model. Models:\n"
        + "\n".join(f"- {m}: {use}" for m, use in models.items())
        + "\nPrefer the default unless the request clearly fits another. Reply as JSON only:\n"
        '{"model": "<one id from the list>", "reason": "<under 12 words>"}'
    )


def excerpt(prompt: str, head: int = 2000, tail: int = 1500) -> str:
    # Long pastes put the ask at the end, so the judge sees both ends and the true length
    if len(prompt) <= head + tail:
        return prompt
    return f"{prompt[:head]}\n[… {len(prompt):,} chars total …]\n{prompt[-tail:]}"


def loaded_model(client: httpx.Client) -> str | None:
    res = client.get(f"{OLLAMA_URL}/api/ps", timeout=2)
    names = [m["name"] for m in res.json().get("models", [])]
    return next((n for n in names if n in JUDGES), None)


def judge(client: httpx.Client, judge_model: str, prompt: str, timeout: float, models: dict) -> dict:
    res = client.post(f"{OLLAMA_URL}/api/chat", timeout=timeout, json={
        "model": judge_model,
        "stream": False,
        "think": False,
        "format": "json",
        # OpenClaw sends shift/truncate false on local chats; a different shift is a
        # different runner, so Ollama's default here reloaded the 27B twice per turn
        "shift": False,
        "truncate": False,
        "options": {"num_ctx": NUM_CTX, "use_mmap": USE_MMAP, "num_predict": 60, "temperature": 0},
        "messages": [
            {"role": "system", "content": prompt_for(models)},
            {"role": "user", "content": excerpt(prompt)},
        ],
    })
    res.raise_for_status()
    pick = json.loads(res.json()["message"]["content"])
    if pick.get("model") not in models:
        raise ValueError(f"judge picked unknown model {pick.get('model')}")
    return pick


def _pick(prompt: str, models: dict) -> str | None:
    try:
        with httpx.Client() as client:
            loaded = loaded_model(client)
            pick = judge(client, loaded or DEFAULT_MODEL, prompt, TIMEOUT if loaded else COLD_TIMEOUT, models)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        # Fails open: a slow or broken judge must never cost the reply
        log.warning("judge failed open, using the default: %r", e)
        return None
    log.info("judge pick=%s reason=%s", pick["model"], str(pick.get("reason", ""))[:120])
    return pick["model"]


def pick_difficulty(prompt: str) -> str | None:
    """hard or normal; None when the judge fails, so the item runs on the default."""
    return _pick(prompt, DIFFICULTY)


def pick_worker(task: str, cloud_allowed: bool) -> str | None:
    """A roster model for a delegated task; None when the judge fails, so the child runs on the default."""
    models = {m: use for m, (t, use) in ROSTER.items() if t == "local" or cloud_allowed}
    return _pick(task, models)
