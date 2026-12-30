# leo-queue

[![ci](https://github.com/Jabril-Mahamud/leo-queue/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Jabril-Mahamud/leo-queue/actions/workflows/ci.yml)

A queue in front of a self-hosted AI assistant that shares one graphics card with my games.

Leo is my assistant, running on [OpenClaw](https://github.com/openclaw/openclaw) with models on my own PC. Before leo-queue, every chat message, scheduled job and heartbeat started a model straight away: in the middle of a game, twice for two quick messages, or hours late when nobody needed it.

leo-queue fixed that. It looks at each one first and decides what happens to it:

| Decision | When |
|---|---|
| **run** | nothing stands in the way |
| **wait** | a game is running, or it needs a cloud model and those are off |
| **cut** | a newer message arrived in the same chat, so the two are merged |
| **skip** | it expired, like a heartbeat held through a game |

It has handled about 1,050 turns on my home server since December 2026, deployed by [YON](https://github.com/Jabril-Mahamud/yon), my deployment platform.

## How it works

```
message, cron or heartbeat
        |
   OpenClaw gateway + plugin/  -- POST /items -->  leo-queue  -->  Postgres
        |                      <-- run | wait | cut | skip --
        |
   runs the turn now, or picks it up later (asks GET /next every 15 s)
```

- **The rules are one function.** `decide()` in [`app/decide.py`](app/decide.py) takes an item and the current state and returns an action and a reason. It touches no database or network, so every rule has a plain unit test.
- **It picks the model too.** The model that's already loaded labels a request normal or hard, so choosing doesn't load a second one.
- **If the queue is down, messages still go through.** The plugin lets them pass untouched: a missed rule is better than a lost message.
- **Failed turns retry**, up to three attempts.
- **It limits delegation.** When the assistant hands work to sub-agents, the queue caps how many, how deep and for how long. Design: [docs/delegation.md](docs/delegation.md).

You can steer it from the chat: `!hard`, `!model kimi`, `!p9` (priority), `!offload on` (use a hosted model and leave the graphics card alone).

## Try it

Needs Docker. This uses SQLite, and no model has to be running: the first request waits for the model check to fail, then uses the default.

```sh
docker build -t leo-queue .
TOKEN=$(openssl rand -hex 16)
docker run --rm -d --name leo-queue -p 127.0.0.1:8000:8000 \
  -e LEO_QUEUE_TOKEN=$TOKEN -e DATABASE_URL=sqlite:////tmp/queue.db leo-queue

api() { curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' "$@"; echo; }
api localhost:8000/state -d '{"gaming": true}'
api localhost:8000/items -d '{"session_key": "demo", "text": "what is on today?"}'   # wait: gaming
api localhost:8000/state -d '{"gaming": false}'
api localhost:8000/next                                                              # now it runs

docker stop leo-queue
```

| Setting | |
|---|---|
| `LEO_QUEUE_TOKEN` | Required. Anyone who can queue an item gets a turn from an agent that may have a shell, so the service won't start without it. |
| `DATABASE_URL` | Required. Postgres in production. |
| `OLLAMA_URL` | Where [Ollama](https://ollama.com) runs. |

`/healthz` and `/metrics` (Prometheus) don't need the token.

## Tests

```sh
docker run --rm -v "$PWD:/src:ro" -w /src leo-queue python -m pytest -q -p no:cacheprovider
node --test "plugin/*.test.js"
```

## Current limits

These are choices that suit one person's setup, and worth knowing before you run it.

- **Built for one person and one graphics card.** The model names in `app/decide.py` are the ones I run; change them to yours. My default is an uncensored community build of Qwen.
- **Run one copy.** Two would both hand out the same waiting item.
- **Delegation is lightly used**, about a dozen real runs so far. A declined task may move to another model, but only when the refusal looks like a mistake. One that names a rule or a harm stands. That check is pattern matching, so it can be wrong.
- **No database migrations yet.** New columns are added by hand at start-up.
- **Retries are simple.** Planned: smarter retries, with clearer instructions and more context when a task fails for an ordinary reason.

## Licence

[Apache 2.0](LICENSE)
