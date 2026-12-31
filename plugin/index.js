// Leo's side of leo-queue: every inbound chat message and
// cron/heartbeat turn becomes a queue item, and the service decides run / wait / skip / cut.
// Takes over gamemode-queue's hold, gamemode-watch's replay and model-router's judge: turn
// those off when this goes in, or a turn is held or routed twice.
// Fails open everywhere: if the service is unreachable, the message goes through untouched.
// Also gates sessions_spawn: a parent's delegation is admitted by the service (delegation.js).
import { execFile } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

import { RETRY_TOOL_BLOCK, isRetrySession, onEnded, onFinal, onSpawned, providerModel, reportRetry, retryArgs, replayDeliveryArgs, runEnd, spawnGate } from "./delegation.js";
import { loopGuard } from "./loop-guard.js";
import { pinGone } from "./pin.js";
import { onStop } from "./stop.js";

const run = promisify(execFile);
// Module scope: both register() copies must count the same calls
const guardToolCall = loopGuard();

const DEFAULT_MODEL = "huihui_ai/Qwen3.8-abliterated:27b";
const DRAIN_MS = 15000;
const TIMEOUT_MS = 5000;
// before_model_resolve runs on every turn: a slow service must not stall it
const RESOLVE_TIMEOUT_MS = 1500;
// POST /items and GET /next may judge on a cold 27B first (90s in the service). /next marks the
// item running before it answers, so giving up early loses the message (2026-12-10, after a game)
const JUDGE_TIMEOUT_MS = 100000;
const AGENT_TIMEOUT_S = 900; // gamemode-watch's replay timeout
// The CLI the gateway itself runs (node + openclaw.mjs), so the drain works on the host and in
// the pod alike, whether or not `openclaw` is on PATH
const OPENCLAW = [process.execPath, process.argv[1]];

const client = (url, token) => async (method, path, body, timeoutMs = TIMEOUT_MS) => {
  const res = await fetch(`${url}${path}`, {
    method,
    signal: AbortSignal.timeout(timeoutMs),
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(`${method} ${path} ${res.status}`);
  return res.status === 204 ? null : res.json();
};

// The service stores naive UTC
const hhmm = (createdAt) =>
  new Date(`${createdAt}Z`).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "Europe/London" });

export default {
  id: "leo-queue",
  name: "Leo queue",
  description: "Queue every chat message and cron/heartbeat turn through leo-queue, which decides run, wait, skip or cut.",
  configSchema: {
    safeParse: (v) => ({ success: true, data: v ?? {} }),
    jsonSchema: {
      type: "object",
      additionalProperties: false,
      properties: { url: { type: "string" }, token: { type: "string" } },
    },
  },
  register(api) {
    const cfg = api.pluginConfig ?? {};
    const url = (cfg.url ?? process.env.LEO_QUEUE_URL ?? "http://localhost:8000").replace(/\/$/, "");
    const call = client(url, cfg.token ?? process.env.LEO_QUEUE_TOKEN);
    // The service is the only record of what runs where: register() runs more than once per
    // gateway (alert-router logs "loaded" twice), so memory written in one hook isn't seen by another
    const session = (sessionKey) => `/sessions/${encodeURIComponent(sessionKey)}`;
    // Sessions already told "queued" during the current hold: one ack each, not one per message.
    // Only before_dispatch reads and writes it, so the instance split can't strand it
    const acked = new Set();

    const create = (body) => call("POST", "/items", body, JUDGE_TIMEOUT_MS);

    api.on("before_dispatch", async (event, ctx) => {
      const sessionKey = event.sessionKey ?? ctx.sessionKey;
      if (!sessionKey) return; // can't replay without a session, so don't hold it
      try {
        const d = await create({ session_key: sessionKey, channel: event.channel ?? ctx.channelId, origin: "chat", text: event.content ?? "" });
        api.logger.info(`[leo-queue] ${d.action} item=${d.id} model=${d.model} session=${sessionKey} reason="${d.reason}"`);
        if (d.action === "run") return void acked.delete(sessionKey);
        if (d.action !== "wait" || acked.has(sessionKey)) return { handled: true };
        acked.add(sessionKey);
        return { handled: true, text: `Queued (${d.reason}). I'll answer when that clears.` };
      } catch (err) {
        api.logger.warn(`[leo-queue] before_dispatch failed open: ${err}`);
      }
    });

    api.on("message_received", onStop(call, api.logger));

    const gateSpawn = spawnGate(call, api.logger);
    api.on("before_tool_call", async (event, ctx) => {
      if (isRetrySession(ctx.sessionKey)) return RETRY_TOOL_BLOCK;
      const d = guardToolCall(event, ctx);
      if (d) {
        api.logger.warn(`[leo-queue] refused ${event.toolName} run=${event.runId ?? ctx.runId} session=${ctx.sessionKey}`);
        return d;
      }
      return gateSpawn(event, ctx);
    });
    api.on("subagent_spawned", onSpawned(call, api.logger));
    api.on("subagent_ended", onEnded(call, api.logger));
    api.on("before_agent_finalize", onFinal(call, api.logger));
    // Don't offer tools a retry can't use (before_tool_call refuses them anyway)
    api.on("before_prompt_build", (_event, ctx) => (isRetrySession(ctx.sessionKey) ? { toolsAllow: [] } : undefined));

    api.on("before_model_resolve", async (_event, ctx) => {
      if (!ctx.sessionKey) return;
      const gone = pinGone(ctx, api.runtime?.config?.current?.()?.models?.providers?.ollama?.models);
      // A /model pick or a CLI --model run is the user's call, not the queue's
      if (!gone && ctx.modelId && ctx.modelId !== DEFAULT_MODEL) return;
      if (gone) api.logger.warn(`[leo-queue] pinned model ${ctx.modelId} is gone from Ollama, not using it session=${ctx.sessionKey}`);
      try {
        const model = (await call("GET", `${session(ctx.sessionKey)}/running`, undefined, RESOLVE_TIMEOUT_MS))?.run_model;
        if (model && model !== DEFAULT_MODEL) return providerModel(model);
      } catch (err) {
        api.logger.warn(`[leo-queue] before_model_resolve failed open: ${err}`);
      }
      if (gone) return providerModel(DEFAULT_MODEL);
    });

    // Replayed runs land here too; the drain's own report by id is then a no-op
    api.on("agent_end", async (event, ctx) => {
      if (!ctx.sessionKey) return;
      try {
        const item = await call("POST", `${session(ctx.sessionKey)}/end`, runEnd(event));
        if (item) api.logger.info(`[leo-queue] ${item.status} item=${item.id} session=${ctx.sessionKey}`);
      } catch (err) {
        api.logger.warn(`[leo-queue] agent_end report failed: ${err}`);
      }
    });

    api.on("before_agent_reply", async (event, ctx) => {
      const sessionKey = ctx.sessionKey ?? `${ctx.trigger}:${ctx.jobId ?? "main"}`;
      try {
        const d = await create({
          session_key: sessionKey,
          // For crons the job id, so the drain can re-run the job itself
          channel: ctx.trigger === "cron" ? ctx.jobId : ctx.channel,
          origin: ctx.trigger,
          text: event.cleanedBody ?? "",
        });
        api.logger.info(`[leo-queue] ${ctx.trigger} ${d.action} item=${d.id} reason="${d.reason}"`);
        if (d.action === "run") return;
        return { handled: true, reason: `leo-queue: ${d.reason}` };
      } catch (err) {
        api.logger.warn(`[leo-queue] before_agent_reply failed open: ${err}`);
      }
    }, { eligibleTriggers: ["cron", "heartbeat"] });

    const replay = async (item) => {
      if (item.origin === "cron") return run(OPENCLAW[0], [OPENCLAW[1], "cron", "run", item.channel], { timeout: AGENT_TIMEOUT_S * 1000 });
      const dir = mkdtempSync(join(tmpdir(), "leo-queue-"));
      const file = join(dir, "message.txt");
      try {
        if (item.origin === "retry") {
          // shortcut: AGENT_TIMEOUT_S, not the child's clamped run_timeout_s, so a retry can outlive its
          // job by up to 15 min. Put the timeout on the item if that matters.
          writeFileSync(file, item.text);
          return await run(OPENCLAW[0], [OPENCLAW[1], ...retryArgs(item, file, AGENT_TIMEOUT_S)], { timeout: (AGENT_TIMEOUT_S + 60) * 1000 });
        }
        writeFileSync(file, `(sent at ${hhmm(item.created_at)}, held until now)\n\n${item.text}`);
        // A handoff is internal agent-to-agent context, never an unsolicited channel post. Unlike a
        // held chat turn it needs no --deliver (and a synthetic parent has no channel to deliver to).
        const delivery = replayDeliveryArgs(item);
        return await run(OPENCLAW[0], [OPENCLAW[1], "agent", "--session-key", item.session_key, "--message-file", file, ...delivery, "--timeout", String(AGENT_TIMEOUT_S)], { timeout: (AGENT_TIMEOUT_S + 60) * 1000 });
      } finally {
        rmSync(dir, { recursive: true, force: true });
      }
    };

    let timer;
    let draining = false;
    const drain = async () => {
      if (draining) return; // a replay can take minutes; one at a time
      draining = true;
      try {
        let item;
        while ((item = await call("GET", "/next", undefined, JUDGE_TIMEOUT_MS))) {
          try {
            await replay(item);
            await call("POST", `/items/${item.id}/done`);
            if (item.origin === "retry") await reportRetry(call, item);
            api.logger.info(`[leo-queue] replayed item=${item.id} session=${item.session_key}`);
          } catch (err) {
            await call("POST", `/items/${item.id}/failed`, { reason: String(err).slice(-500) });
            if (item.origin === "retry") await reportRetry(call, item, err).catch(() => {});
            api.logger.warn(`[leo-queue] replay failed item=${item.id}: ${err}`);
          }
        }
      } catch (err) {
        api.logger.warn(`[leo-queue] drain skipped: ${err}`);
      } finally {
        draining = false;
      }
    };

    // A service runs only in the gateway, not in every CLI process that loads the plugin
    api.registerService({
      id: "leo-queue-drain",
      start: () => { timer = setInterval(drain, DRAIN_MS); },
      stop: () => clearInterval(timer),
    });
  },
};
