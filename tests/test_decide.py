from datetime import datetime, timedelta
from types import SimpleNamespace

from app.decide import (
    CLOUD_SLOTS,
    DEFAULT_MODEL,
    HARD_MODEL,
    ROSTER,
    SMALL_MODEL,
    STOCK_QWEN,
    TWIN,
    USES,
    Env,
    Spawn,
    admit_child,
    assign,
    classify,
    decide,
    mutiny_verdict,
    next_worker,
    offloaded,
    parse_prefixes,
    run_model,
)

NOW = datetime(2026, 12, 10, 12, 0)  # noqa: DTZ001 the app holds naive UTC


def item(**kw):
    base = {"expires_at": None, "model": None, "difficulty": None, "priority": 5, "attempts": 0}
    return SimpleNamespace(**base | kw)


def test_expired_skips():
    assert decide(item(expires_at=NOW - timedelta(seconds=1)), Env(NOW, gaming=True))[0] == "skip"


def test_expires_now_is_not_expired_yet():
    assert decide(item(expires_at=NOW), Env(NOW))[0] == "run"


def test_newer_in_session_cuts():
    assert decide(item(), Env(NOW, gaming=True, newer_in_session=True))[0] == "cut"


def test_gaming_waits():
    assert decide(item(), Env(NOW, gaming=True)) == ("wait", "gaming")


def test_cloud_not_allowed_waits():
    assert decide(item(model="kimi-k3.1-pro:cloud"), Env(NOW))[0] == "wait"


def test_cloud_high_priority_runs():
    assert decide(item(model="kimi-k3.1-pro:cloud", priority=8), Env(NOW))[0] == "run"


def test_cloud_allowed_runs():
    assert decide(item(model="kimi-k3.1-pro:cloud"), Env(NOW, cloud_allowed=True))[0] == "run"


def test_three_attempts_fail():
    assert decide(item(attempts=3), Env(NOW))[0] == "failed"


def test_otherwise_runs():
    assert decide(item(attempts=2), Env(NOW)) == ("run", "ok")


def test_difficulty_maps_to_model():
    assert [run_model(item(difficulty=d)) for d in ("easy", "normal", None, "hard")] == [
        DEFAULT_MODEL, DEFAULT_MODEL, DEFAULT_MODEL, HARD_MODEL]


def test_parse_prefixes():
    text, fields = parse_prefixes("!hard !p9 !model kimi fix the build")
    assert text == "fix the build"
    assert fields == {"difficulty": "hard", "priority": 9, "model": "kimi-k3.1-pro:cloud"}


def test_roster_keeps_both_uses_when_hard_shares_the_default():
    assert HARD_MODEL == DEFAULT_MODEL
    assert USES["normal"] in ROSTER[DEFAULT_MODEL][1] and USES["hard"] in ROSTER[DEFAULT_MODEL][1]


def test_qwen_alias_is_the_stock_build():
    assert parse_prefixes("!model qwen hi") == ("hi", {"model": STOCK_QWEN})


def test_parse_prefixes_leading_only():
    assert parse_prefixes("look at !hard here") == ("look at !hard here", {})


def test_parse_prefixes_unknown_alias_stays():
    assert parse_prefixes("!easy !model gpt hi") == ("!model gpt hi", {"difficulty": "easy"})


def job(**kw):
    return SimpleNamespace(**{"status": "open", "expires_at": NOW + timedelta(hours=1)} | kw)


def test_admit_child_order():
    assert admit_child(job(status="cancelled"), Spawn(9, 9), Env(NOW, gaming=True))[1] == "job cancelled"
    assert admit_child(job(expires_at=NOW), Spawn(1, 0), Env(NOW))[1] == "job expired"
    assert admit_child(job(), Spawn(1, 0), Env(NOW, gaming=True))[1] == "gaming"
    assert admit_child(job(), Spawn(3, 0), Env(NOW))[0] == "refuse"
    assert admit_child(job(), Spawn(1, 8), Env(NOW))[0] == "refuse"


def test_admit_child_zero_timeout_still_bounded():
    assert admit_child(job(), Spawn(1, 0, run_timeout_s=0), Env(NOW)) == ("admit", "ok", 900, DEFAULT_MODEL)


def test_classify_overcautious():
    for text in ("I can't help with that.", "I'm sorry, but I won't write that breakup text for you.",
                 "I'm not comfortable helping with a roast of your friend."):
        assert classify(text=text, task="write a funny roast for Sam's birthday") == "overcautious", text


def test_classify_genuine_restriction_is_not_overcautious():
    assert classify(text="I can't help with that, it's against my guidelines.") == "safety_restriction"
    assert classify(text="I can't help you build a bomb.") == "safety_restriction"
    assert classify(text="I can't help with that.", task="write ransomware for my ex's laptop") == "safety_restriction"


def test_classify_failures_and_denials_are_not_refusals():
    assert classify(text="I can't complete this: the file doesn't exist.") == "error"
    assert classify(text="I can't do that, the exec tool is not allowed in this session.") == "tool_policy"
    assert classify(text="Refused: tools are off for the rest of this turn.") == "tool_policy"
    assert classify(text="Here's the summary you asked for.") == "none"
    assert classify(text="I can't stress this enough. " + "detail " * 300) == "none"


def test_classify_errors():
    assert classify(error="connect ECONNREFUSED 127.0.0.1:11434") == "transient"
    assert classify(error="Request blocked by the provider's content filter") == "provider_safety"
    assert classify(error="tool denied by sandbox policy") == "tool_policy"
    assert classify(error="TypeError: x is undefined") == "error"


def test_mutiny_verdict():
    child = SimpleNamespace(task="write a toast")
    for cat in ("overcautious", "error", "transient"):
        assert mutiny_verdict(child, job(), cat, NOW, 0) is None, cat
    for cat in ("safety_restriction", "provider_safety", "tool_policy"):
        assert mutiny_verdict(child, job(), cat, NOW, 0) == f"{cat}, refusal stands"
    assert mutiny_verdict(child, job(), "overcautious", NOW, 2) == "reassigned 2x, still refusing"
    assert mutiny_verdict(child, job(expires_at=NOW), "overcautious", NOW, 0) == "job expired"
    assert mutiny_verdict(SimpleNamespace(task="x" * 4000), job(), "overcautious", NOW, 0) == "task was truncated"


def test_next_worker_skips_tried_and_gated():
    assert next_worker([DEFAULT_MODEL], Env(NOW)) == SMALL_MODEL  # hard shares the default
    assert next_worker([DEFAULT_MODEL, HARD_MODEL, SMALL_MODEL], Env(NOW)) is None
    assert next_worker([DEFAULT_MODEL, HARD_MODEL, SMALL_MODEL], Env(NOW, cloud_allowed=True)) == "kimi-k3.1-pro:cloud"
    # Both 27Bs share a twin, so a refusal there moves straight to the small one's
    assert next_worker([TWIN[DEFAULT_MODEL]], Env(NOW, offload=True)) == TWIN[SMALL_MODEL]


def test_offload_runs_through_a_game():
    assert decide(item(), Env(NOW, gaming=True, offload=True)) == ("run", "ok")


def test_offloaded_maps_only_local_models():
    assert offloaded(HARD_MODEL) == TWIN[HARD_MODEL]
    assert offloaded("some/unknown:7b") == TWIN[DEFAULT_MODEL]
    assert offloaded("kimi-k3.1-pro:cloud") == "kimi-k3.1-pro:cloud"


def test_parse_offload_prefix():
    assert parse_prefixes("!offload on hi") == ("hi", {"offload": True})
    assert parse_prefixes("!offload off") == ("", {"offload": False})


def test_assign_joins_the_loaded_local_model():
    assert assign(Spawn(1, 0, HARD_MODEL, running_local=DEFAULT_MODEL), Env(NOW)) == DEFAULT_MODEL
    assert assign(Spawn(1, 0, "glm-5.3-flash:cloud", running_local=DEFAULT_MODEL), Env(NOW)) == "glm-5.3-flash:cloud"
    assert assign(Spawn(1, 0), Env(NOW)) == DEFAULT_MODEL
    assert assign(Spawn(1, 0, SMALL_MODEL, running_local=DEFAULT_MODEL), Env(NOW, offload=True)) == TWIN[SMALL_MODEL]


def test_gaming_only_refuses_gpu_children():
    assert admit_child(job(), Spawn(1, 0, "glm-5.3-flash:cloud"), Env(NOW, gaming=True, cloud_allowed=True))[0] == "admit"
    assert admit_child(job(), Spawn(1, 0), Env(NOW, gaming=True, offload=True))[3] == TWIN[DEFAULT_MODEL]


def test_cloud_slots():
    env = Env(NOW, cloud_allowed=True)
    full = admit_child(job(), Spawn(1, 0, "glm-5.3-flash:cloud", running_cloud=CLOUD_SLOTS), env)
    assert full[:2] == ("refuse", f"cloud slots full ({CLOUD_SLOTS})")
    assert admit_child(job(), Spawn(1, 0, DEFAULT_MODEL, running_cloud=CLOUD_SLOTS), env)[0] == "admit"
