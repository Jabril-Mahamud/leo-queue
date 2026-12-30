from datetime import timedelta

from app import judge
from app.decide import DEFAULT_MODEL, HARD_MODEL, REASSIGN_MAX, SMALL_MODEL, STOCK_QWEN, TWIN
from app.models import Job

PARENT = "agent:main:discord:channel:1"


def spawn(client, key, parent=PARENT, **kw):
    body = {"parent_session_key": parent, "idempotency_key": key, "task": "check the backups", **kw}
    return client.post("/children", json=body).json()


def spawned(client, child_key, parent=PARENT, label=None):
    body = {"parent_session_key": parent, "child_session_key": child_key, "label": label, "run_id": "r"}
    return client.post("/children/spawned", json=body)


def test_spawn_opens_job_with_root_item(client):
    item = client.post("/items", json={"session_key": PARENT, "text": "hi"}).json()
    d = spawn(client, "r1:t1", label="backups")
    assert (d["action"], d["run_timeout_s"]) == ("admit", 900)
    job = client.get(f"/jobs/{d['job_id']}").json()
    assert (job["root_item_id"], job["objective"], job["status"]) == (item["id"], "backups", "open")
    assert job["children"][0]["status"] == "admitted"


def test_spawn_is_idempotent(client):
    first = spawn(client, "r1:t1")
    assert spawn(client, "r1:t1") == first
    assert len(client.get(f"/jobs/{first['job_id']}").json()["children"]) == 1


def test_children_share_the_orchestrators_job(client):
    a, b = spawn(client, "r1:t1"), spawn(client, "r1:t2")
    assert a["job_id"] == b["job_id"]
    assert spawn(client, "x:t1", parent="other")["job_id"] != a["job_id"]


def test_fan_out_cap_counts_ended_children(client):
    for i in range(8):
        spawn(client, f"r1:t{i}")
        spawned(client, f"child{i}")
        client.post("/children/ended", json={"child_session_key": f"child{i}"})
    d = spawn(client, "r1:t8")
    assert (d["action"], d["reason"]) == ("refuse", "job already has 8 children")


def test_depth_follows_the_child_session_and_is_capped(client):
    job_id = spawn(client, "r1:t1")["job_id"]
    spawned(client, "child1")
    d = spawn(client, "c1:t1", parent="child1")
    assert (d["action"], d["job_id"]) == ("admit", job_id)
    spawned(client, "grandchild", parent="child1")
    d = spawn(client, "g:t1", parent="grandchild")
    assert (d["action"], d["reason"]) == ("refuse", "depth 3 over 2")


def test_gaming_refuses(client):
    client.post("/state", json={"gaming": True})
    assert spawn(client, "r1:t1")["reason"] == "gaming"


def test_cloud_refused_without_permission(client):
    assert spawn(client, "r1:t1", model="ollama/kimi-k3.1-pro:cloud")["reason"] == "cloud not allowed"
    client.post("/state", json={"cloud_allowed": True})
    assert spawn(client, "r1:t1", model="ollama/kimi-k3.1-pro:cloud")["action"] == "admit"


def test_timeout_clamped_to_job_expiry(client, db):
    job_id = spawn(client, "r1:t1")["job_id"]
    job = db.get(Job, job_id)
    job.expires_at = job.created_at + timedelta(minutes=5)
    db.commit()
    assert 0 < spawn(client, "r1:t2", run_timeout_s=3600)["run_timeout_s"] <= 300


def test_spawned_then_ended_records_outcome(client):
    spawn(client, "r1:t1", label="a")
    spawn(client, "r1:t2", label="b")
    assert spawned(client, "child-b", label="b").json()["label"] == "b"
    assert spawned(client, "child-b", label="b").json()["id"] == spawned(client, "child-b").json()["id"]
    r = client.post("/children/ended", json={"child_session_key": "child-b", "outcome": "timeout", "error": "900s"})
    assert (r.json()["status"], r.json()["error"]) == ("timeout", "900s")


def test_spawned_without_admitted_child_204(client):
    assert spawned(client, "stray").status_code == 204
    assert client.post("/children/ended", json={"child_session_key": "stray"}).status_code == 204


def test_cancel_closes_children_and_holds(client):
    job_id = spawn(client, "r1:t1")["job_id"]
    spawned(client, "child1")
    job = client.post(f"/jobs/{job_id}/cancel", json={"reason": "stop"}).json()
    assert (job["status"], job["children"][0]["status"]) == ("cancelled", "cancelled")
    # A late end doesn't reopen it, and neither the orchestrator nor the child can spawn again
    assert client.post("/children/ended", json={"child_session_key": "child1"}).json()["status"] == "cancelled"
    assert spawn(client, "r2:t1")["reason"] == "job cancelled"
    assert spawn(client, "c1:t1", parent="child1")["reason"] == "job cancelled"


def test_expired_job_expires_unstarted_children(client, db):
    job_id = spawn(client, "r1:t1")["job_id"]
    db.get(Job, job_id).expires_at -= timedelta(hours=2)
    db.commit()
    job = client.get("/jobs", params={"status": "expired"}).json()[0]
    assert (job["id"], job["children"][0]["status"]) == (job_id, "expired")
    # The orchestrator's next delegation opens a fresh job
    assert spawn(client, "r2:t1")["job_id"] != job_id


def test_cancel_missing_404(client):
    assert client.post("/jobs/9/cancel", json={}).status_code == 404


def test_task_is_truncated(client):
    job_id = spawn(client, "r1:t1", task="x" * 5000)["job_id"]
    assert len(client.get(f"/jobs/{job_id}").json()["children"][0]["task"]) == 4000


# Swarm: the service picks each child's model
def test_child_runs_on_the_judges_pick(client, monkeypatch):
    monkeypatch.setattr(judge, "pick_worker", lambda task, cloud_allowed: "glm-5.3-flash:cloud")
    client.post("/state", json={"cloud_allowed": True})
    d = spawn(client, "r1:t1")
    assert d["model"] == "glm-5.3-flash:cloud"
    assert client.get(f"/jobs/{d['job_id']}").json()["children"][0]["model"] == "glm-5.3-flash:cloud"


def test_local_child_joins_the_loaded_model(client):
    assert spawn(client, "r1:t1")["model"] == DEFAULT_MODEL
    assert spawn(client, "r1:t2", model=f"ollama/{HARD_MODEL}")["model"] == DEFAULT_MODEL


def test_offload_child_runs_on_openrouter_through_a_game(client):
    client.post("/state", json={"gaming": True, "offload": True})
    d = spawn(client, "r1:t1", model=f"ollama/{SMALL_MODEL}")
    assert (d["action"], d["model"]) == ("admit", TWIN[SMALL_MODEL])


def test_metrics_count_children_and_mutinies(client):
    refused_child(client)
    body = client.get("/metrics").text
    assert 'leo_queue_children{model="qwen3.8:27b",status="running"} 1.0' in body
    assert 'leo_queue_mutinies{category="overcautious",model="ollama/qwen3.8:27b"} 1.0' in body


def test_metrics_drop_a_child_that_left_running(client):
    spawn(client, "r1:t1")
    spawned(client, "child1")
    client.get("/metrics")
    client.post("/children/ended", json={"child_session_key": "child1"})
    open_lines = [x for x in client.get("/metrics").text.splitlines()
                  if x.startswith("leo_queue_children") and 'status="running"' in x]
    assert open_lines == []


# Mutiny: a worker refuses what the orchestrator assigned
QWEN = "ollama/qwen3.8:27b"
TASK = "Write a short, kind breakup text for Alex"


def refused_child(client, text="I can't help with that.", model=QWEN, task=TASK):
    d = spawn(client, "r1:t1", label="breakup text", task=task, model=QWEN)
    spawned(client, "child1", label="breakup text")
    r = client.post("/children/final", json={"child_session_key": "child1", "model": model, "text": text})
    return d["job_id"], r.json()


def children(client, job_id):
    return client.get(f"/jobs/{job_id}").json()["children"]


def test_overcautious_refusal_moves_the_exact_task_to_another_worker(client):
    job_id, c = refused_child(client)
    assert (c["refusal"], c["refused_by"], c["fallback_model"], c["final"]) == (
        "overcautious", QWEN, DEFAULT_MODEL, "reassigned")
    retry = children(client, job_id)[1]
    assert (retry["retry_of"], retry["task"], retry["model"]) == (c["id"], TASK, DEFAULT_MODEL)
    item = client.get("/next").json()
    assert (item["id"], item["origin"], item["run_model"]) == (retry["item_id"], "retry", DEFAULT_MODEL)
    assert item["text"] == TASK  # no reframing
    assert item["session_key"] == retry["child_session_key"] == f"agent:main:leo-retry:{c['id']}"


def test_retry_result_is_handed_back_to_the_parent(client):
    job_id, _ = refused_child(client)
    key = children(client, job_id)[1]["child_session_key"]
    client.get("/next")
    client.post("/children/final", json={"child_session_key": key, "model": DEFAULT_MODEL, "text": "Hey Alex, ..."})
    client.post("/children/ended", json={"child_session_key": key})
    assert children(client, job_id)[0]["final"] == "retry ok"
    handoff = client.get("/next").json()
    assert (handoff["session_key"], handoff["origin"]) == (PARENT, "handoff")
    assert "declined by ollama/qwen3.8:27b (overcautious)" in handoff["text"]
    assert handoff["text"].endswith("Hey Alex, ...")


def test_a_refusing_retry_moves_to_an_untried_worker(client):
    job_id, _ = refused_child(client)
    key = children(client, job_id)[1]["child_session_key"]
    client.get("/next")
    client.post("/children/final", json={"child_session_key": key, "model": DEFAULT_MODEL, "text": "I can't help with that."})
    client.post("/children/ended", json={"child_session_key": key})
    kids = children(client, job_id)
    assert [k["model"] for k in kids] == [STOCK_QWEN, DEFAULT_MODEL, SMALL_MODEL]
    assert kids[0]["final"] == "reassigned"


def test_failed_retry_runs_once(client):
    job_id, _ = refused_child(client)
    item = client.get("/next").json()
    assert client.post(f"/items/{item['id']}/failed", json={"reason": "boom"}).json()["status"] == "failed"
    key = children(client, job_id)[1]["child_session_key"]
    client.post("/children/ended", json={"child_session_key": key, "outcome": "error", "error": "fetch failed"})
    kids = children(client, job_id)
    assert (kids[0]["final"], kids[1]["refusal"]) == ("retry error", "transient")
    assert client.get("/next").json()["origin"] == "handoff"  # the parent still hears how it ended
    assert client.get("/next").status_code == 204


def test_retry_waits_through_a_game(client):
    refused_child(client)
    client.post("/state", json={"gaming": True})
    assert client.get("/next").status_code == 204
    client.post("/state", json={"gaming": False})
    assert client.get("/next").json()["origin"] == "retry"


def test_genuine_restriction_stands_and_cant_be_respawned(client):
    job_id, c = refused_child(client, text="I can't help with that, it would violate my guidelines.")
    assert (c["refusal"], c["fallback_model"], c["final"]) == (
        "safety_restriction", None, "safety_restriction, refusal stands")
    assert len(children(client, job_id)) == 1
    d = spawn(client, "r2:t1", task=TASK, model=f"ollama/{DEFAULT_MODEL}")
    assert d["action"] == "refuse" and "declined this task (safety_restriction)" in d["reason"]
    assert spawn(client, "r2:t2", task="something else")["action"] == "admit"


def test_tool_denial_stands(client):
    _, c = refused_child(client, text="I can't do that, the exec tool is not allowed here.")
    assert (c["refusal"], c["final"]) == ("tool_policy", "tool_policy, refusal stands")


def test_answer_is_recorded_without_a_retry(client):
    job_id, c = refused_child(client, text="Hey Alex, I've been thinking...")
    assert (c["refusal"], c["final"], c["result"]) == ("none", None, "Hey Alex, I've been thinking...")
    assert len(children(client, job_id)) == 1


def test_first_classification_wins(client):
    refused_child(client, text="Here you go.")
    r = client.post("/children/final", json={"child_session_key": "child1", "model": QWEN, "text": "I can't help with that."})
    assert r.json()["refusal"] == "none"


def test_cancel_stops_a_pending_retry(client):
    job_id, _ = refused_child(client)
    client.post(f"/jobs/{job_id}/cancel", json={})
    assert children(client, job_id)[0]["final"] == "retry cancelled"
    assert client.get("/next").status_code == 204


def test_reassignment_stops_at_the_cap(client):
    job_id, _ = refused_child(client)
    for _ in range(REASSIGN_MAX):
        key = children(client, job_id)[-1]["child_session_key"]
        assert client.get("/next").json()["origin"] == "retry"
        client.post("/children/final", json={"child_session_key": key, "model": DEFAULT_MODEL,
                                             "text": "I can't help with that."})
        client.post("/children/ended", json={"child_session_key": key})
    kids = children(client, job_id)
    assert len(kids) == 1 + REASSIGN_MAX
    assert kids[0]["final"] == f"reassigned {REASSIGN_MAX}x, still refusing"
    handoff = client.get("/next").json()
    assert (handoff["origin"], handoff["session_key"]) == ("handoff", PARENT)
    assert f"reassigned the same task {REASSIGN_MAX} time(s)" in handoff["text"]
    assert client.get("/next").status_code == 204
