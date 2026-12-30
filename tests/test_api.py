import os
import subprocess
import sys
from datetime import timedelta

import httpx
import pytest

from app import judge
from app.decide import DEFAULT_MODEL, HARD_MODEL, TWIN
from app.models import Item


def post(client, text, session="s1", origin="chat"):
    return client.post("/items", json={"session_key": session, "channel": "discord", "origin": origin, "text": text}).json()


def test_create_runs(client):
    r = post(client, "!hard hello")
    assert (r["action"], r["model"]) == ("run", HARD_MODEL)
    assert client.get("/items", params={"status": "running"}).json()[0]["text"] == "hello"


def test_create_waits_while_gaming(client):
    client.post("/state", json={"gaming": True})
    assert post(client, "hi")["action"] == "wait"


def test_heartbeat_skips_after_game(client):
    client.post("/state", json={"gaming": True})
    assert post(client, "beat", origin="heartbeat")["action"] == "wait"
    client.post("/state", json={"gaming": False})
    assert client.get("/next").status_code == 204
    assert client.get("/items", params={"status": "skipped"}).json()[0]["text"] == "beat"


def test_cut_merges_into_newest(client):
    client.post("/state", json={"gaming": True})
    post(client, "!hard one")
    post(client, "two")
    post(client, "other", session="s2")
    newest = post(client, "!p7 three")
    # Each arrival absorbs the one before it, so the chain ends in the newest
    assert len(client.get("/items", params={"status": "cut"}).json()) == 2
    client.post("/state", json={"gaming": False})
    nxt = client.get("/next").json()
    assert nxt["text"] == "other"
    nxt = client.get("/next").json()
    assert (nxt["id"], nxt["text"], nxt["difficulty"], nxt["priority"]) == (newest["id"], "one\n\ntwo\n\nthree", "hard", 7)
    assert (nxt["status"], nxt["attempts"]) == ("running", 1)
    assert client.get("/next").status_code == 204


def test_failed_retries_then_fails(client):
    client.post("/state", json={"gaming": True})
    item_id = post(client, "hi")["id"]
    client.post("/state", json={"gaming": False})
    for _ in range(3):
        assert client.get("/next").json()["id"] == item_id
        client.post(f"/items/{item_id}/failed", json={"reason": "boom"})
    assert client.get("/next").status_code == 204
    assert client.get("/items", params={"status": "failed"}).json()[0]["attempts"] == 3


def test_patch_recomputes_model(client):
    client.post("/state", json={"gaming": True})
    item_id = post(client, "hi")["id"]
    r = client.patch(f"/items/{item_id}", json={"model": "kimi"}).json()
    assert r["run_model"] == "kimi-k3.1-pro:cloud"
    r = client.patch(f"/items/{item_id}", json={"model": None, "difficulty": "hard"}).json()
    assert r["run_model"] == HARD_MODEL


def test_patch_missing_404(client):
    assert client.patch("/items/99", json={"priority": 1}).json() == {"detail": "item not found"}


def test_done(client):
    item_id = post(client, "hi")["id"]
    assert client.post(f"/items/{item_id}/done").json()["status"] == "done"


def test_metrics_counts_by_status(client):
    post(client, "hi")
    body = client.get("/metrics").text
    assert 'leo_queue_items{status="running"} 1.0' in body
    assert 'leo_queue_items{status="waiting"} 0.0' in body


def test_token_required(client):
    assert client.get("/items").status_code == 200
    for wrong in ("", "Bearer ", "Bearer nope", "Bearer caf\u00e9".encode("latin-1")):
        assert client.get("/items", headers={"Authorization": wrong}).status_code == 401
    del client.headers["Authorization"]
    assert client.get("/items").status_code == 401
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("token", [None, ""])
def test_no_token_no_start(token):
    env = {k: v for k, v in os.environ.items() if k != "LEO_QUEUE_TOKEN"}
    if token is not None:
        env["LEO_QUEUE_TOKEN"] = token
    started = subprocess.run([sys.executable, "-c", "import app.main"], env=env, capture_output=True, text=True, check=False)
    assert started.returncode != 0
    assert "LEO_QUEUE_TOKEN" in started.stderr


def test_judge_fails_open(client, monkeypatch):
    monkeypatch.undo()  # the real pick_difficulty, Ollama unreachable

    def boom(*a, **kw):
        raise httpx.ConnectError("ollama down")

    monkeypatch.setattr(httpx.Client, "get", boom)
    assert judge.pick_difficulty("hi") is None
    assert post(client, "hi")["model"] == DEFAULT_MODEL


def test_judge_picks_hard(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(judge, "loaded_model", lambda c: None)
    offered = []

    def fake(c, m, p, t, models):
        offered.append(set(models))
        return {"model": "hard", "reason": "tools"}

    monkeypatch.setattr(judge, "judge", fake)
    assert judge.pick_difficulty("run my tests") == "hard"
    # The judge picks a label, so it keeps two choices even when both labels run on one model
    assert offered == [{"normal", "hard"}]


def test_pick_worker_offers_cloud_only_when_allowed(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(judge, "loaded_model", lambda c: None)
    offered = []

    def fake(c, m, p, t, models):
        offered.append(set(models))
        return {"model": HARD_MODEL}

    monkeypatch.setattr(judge, "judge", fake)
    assert judge.pick_worker("x", False) == judge.pick_worker("x", True) == HARD_MODEL
    assert not any(m.endswith(":cloud") for m in offered[0]) and "kimi-k3.1-pro:cloud" in offered[1]


def test_offload_prefix_runs_on_the_twin_through_a_game(client):
    client.post("/state", json={"gaming": True})
    r = post(client, "!offload on hello")
    assert (r["action"], r["model"]) == ("run", TWIN[DEFAULT_MODEL])
    assert client.post("/state", json={}).json()["offload"] is True
    post(client, "!offload off")
    assert post(client, "hi", session="s2")["action"] == "wait"


def test_excerpt_keeps_both_ends():
    s = judge.excerpt("a" * 3000 + "b" * 3000)
    assert s.startswith("a" * 2000) and s.endswith("b" * 1500) and "6,000 chars total" in s


# The plugin finds a session's run by key: its hook instances share no memory (register() runs twice)
SESSION = "agent:main:discord:channel:1"


def test_session_running_returns_newest(client):
    post(client, "one", session=SESSION)
    newest = post(client, "!hard two", session=SESSION)
    r = client.get(f"/sessions/{SESSION}/running").json()
    assert (r["id"], r["run_model"]) == (newest["id"], HARD_MODEL)


def test_session_running_none_204(client):
    assert client.get(f"/sessions/{SESSION}/running").status_code == 204


def test_session_end_done_closes_older(client):
    older = post(client, "/new", session=SESSION)["id"]
    newest = post(client, "hi", session=SESSION)["id"]
    other = post(client, "hi", session="s2")["id"]
    r = client.post(f"/sessions/{SESSION}/end", json={"ok": True}).json()
    assert (r["id"], r["status"]) == (newest, "done")
    items = {i["id"]: i for i in client.get("/items").json()}
    assert (items[older]["status"], items[older]["reason"]) == ("done", "superseded")
    assert items[other]["status"] == "running"


def test_session_end_failure_goes_back_in_line(client):
    post(client, "hi", session=SESSION)
    r = client.post(f"/sessions/{SESSION}/end", json={"ok": False, "reason": "boom"}).json()
    assert (r["status"], r["reason"]) == ("waiting", "boom")


def test_session_end_nothing_running_204(client):
    assert client.post(f"/sessions/{SESSION}/end", json={"ok": True}).status_code == 204


def test_finish_ignores_ended_item(client):
    # The drain reports by id after agent_end already ended the run; that must not resurrect it
    item_id = post(client, "hi", session=SESSION)["id"]
    client.post(f"/sessions/{SESSION}/end", json={"ok": True})
    assert client.post(f"/items/{item_id}/failed", json={"reason": "late"}).json()["status"] == "done"


def test_next_closes_stale_run(client, db):
    # A cron another plugin answers (memory-core's dreaming) never fires agent_end (item 27, 2026-12-11)
    stale = post(client, "dream", session="cron:a:run:1", origin="cron")["id"]
    fresh = post(client, "hi", session="s2")["id"]
    db.get(Item, stale).created_at -= timedelta(hours=2)
    db.commit()
    assert client.get("/next").status_code == 204
    items = {i["id"]: i for i in client.get("/items").json()}
    assert (items[stale]["status"], items[stale]["reason"]) == ("skipped", "no run end reported")
    assert items[fresh]["status"] == "running"


def test_expired_running_item_is_not_replayed(client):
    # The plugin's /stop expires a running item; its late failure must not bring it back
    item_id = post(client, "hi")["id"]
    client.patch(f"/items/{item_id}", json={"expires_at": "2020-01-01T00:00:00Z"})
    client.post(f"/items/{item_id}/failed", json={"reason": "lane cleared"})
    assert client.get("/next").status_code == 204
    assert client.get("/items", params={"status": "skipped"}).json()[0]["id"] == item_id
