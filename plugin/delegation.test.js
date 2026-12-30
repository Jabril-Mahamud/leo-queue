import assert from "node:assert/strict";
import { test } from "node:test";

import { RETRY_TOOL_BLOCK, isRetrySession, modelRef, onEnded, onFinal, onSpawned, providerModel, reportRetry, retryArgs, replayDeliveryArgs, runEnd, spawnGate } from "./delegation.js";

const log = { info() {}, warn() {} };
const recorder = (reply) => {
  const calls = [];
  const call = async (method, path, body) => {
    calls.push({ method, path, body });
    if (reply instanceof Error) throw reply;
    return reply;
  };
  return { calls, call };
};
const ctx = { sessionKey: "agent:main:main", runId: "r1" };
const event = (params = {}) => ({ toolName: "sessions_spawn", toolCallId: "t1", params: { task: "look", ...params } });

test("admitted spawn has its run timeout clamped by the service", async () => {
  const { calls, call } = recorder({ action: "admit", reason: "ok", job_id: 1, child_id: 2, run_timeout_s: 300 });
  const r = await spawnGate(call, log)(event({ label: "x", runTimeoutSeconds: 3600 }), ctx);
  assert.deepEqual(r, { params: { task: "look", label: "x", runTimeoutSeconds: 300 } });
  assert.equal(calls[0].body.idempotency_key, "r1:t1");
  assert.equal(calls[0].body.run_timeout_s, 3600);
});

test("admitted spawn runs on the model the service assigned", async () => {
  const { call } = recorder({ action: "admit", reason: "ok", job_id: 1, child_id: 2, run_timeout_s: 900, model: "glm-5.3-flash:cloud" });
  const r = await spawnGate(call, log)(event({ model: "ollama/qwen3.8:27b" }), ctx);
  assert.equal(r.params.model, "ollama/glm-5.3-flash:cloud");
});

test("OpenRouter twins keep their provider", () => {
  assert.equal(modelRef("openrouter/qwen/qwen3.8-27b"), "openrouter/qwen/qwen3.8-27b");
  assert.deepEqual(providerModel("openrouter/qwen/qwen3.8-27b"), { providerOverride: "openrouter", modelOverride: "qwen/qwen3.8-27b" });
  assert.deepEqual(providerModel("huihui_ai/Qwen3.8-abliterated:27b"), { providerOverride: "ollama", modelOverride: "huihui_ai/Qwen3.8-abliterated:27b" });
});

test("refused spawn is blocked with the reason", async () => {
  const { call } = recorder({ action: "refuse", reason: "gaming" });
  const r = await spawnGate(call, log)(event(), ctx);
  assert.equal(r.block, true);
  assert.match(r.blockReason, /gaming/);
});

test("other tools and sessionless calls never reach the service", async () => {
  const { calls, call } = recorder({ action: "refuse", reason: "x" });
  assert.equal(await spawnGate(call, log)({ toolName: "exec", params: {} }, ctx), undefined);
  assert.equal(await spawnGate(call, log)(event(), {}), undefined);
  assert.equal(calls.length, 0);
});

test("service down fails open", async () => {
  const { call } = recorder(new Error("ECONNREFUSED"));
  assert.equal(await spawnGate(call, log)(event(), ctx), undefined);
});

test("spawns without a call id don't share an idempotency key", async () => {
  const { calls, call } = recorder({ action: "admit", reason: "ok", run_timeout_s: 900 });
  const gate = spawnGate(call, log);
  await gate({ toolName: "sessions_spawn", params: {} }, ctx);
  await gate({ toolName: "sessions_spawn", params: {} }, ctx);
  assert.notEqual(calls[0].body.idempotency_key, calls[1].body.idempotency_key);
});

test("spawned and ended are reported by session key", async () => {
  const { calls, call } = recorder(null);
  await onSpawned(call, log)({ childSessionKey: "agent:main:subagent:u", label: "x", runId: "cr" }, { requesterSessionKey: "agent:main:main" });
  await onEnded(call, log)({ targetSessionKey: "agent:main:subagent:u", targetKind: "subagent", outcome: "timeout" });
  await onEnded(call, log)({ targetSessionKey: "k", error: "boom" });
  assert.deepEqual(calls.map((c) => c.path), ["/children/spawned", "/children/ended", "/children/ended"]);
  assert.equal(calls[0].body.parent_session_key, "agent:main:main");
  assert.deepEqual([calls[1].body.outcome, calls[2].body.outcome], ["timeout", "error"]);
});

test("a child's final answer is reported as is, and never revised", async () => {
  const { calls, call } = recorder({ id: 1, refusal: "overcautious", final: "retrying" });
  const r = await onFinal(call, log)({ sessionKey: "agent:main:subagent:u", provider: "ollama", model: "qwen3.8:27b", lastAssistantMessage: "I can't help with that." });
  assert.equal(r, undefined);
  assert.deepEqual(calls[0].body, { child_session_key: "agent:main:subagent:u", model: "ollama/qwen3.8:27b", text: "I can't help with that." });
});

test("only child and retry sessions report their final answer", async () => {
  const { calls, call } = recorder(null);
  await onFinal(call, log)({ sessionKey: "agent:main:discord:channel:1", lastAssistantMessage: "I can't" });
  await onFinal(call, log)({ sessionKey: "agent:main:leo-retry:3", model: "ollama/x", lastAssistantMessage: "done" });
  assert.deepEqual(calls.map((c) => [c.body.child_session_key, c.body.model]), [["agent:main:leo-retry:3", "ollama/x"]]);
});

test("final report fails open", async () => {
  const { call } = recorder(new Error("down"));
  assert.equal(await onFinal(call, log)({ sessionKey: "agent:main:subagent:u" }), undefined);
});

test("retry runs the exact task on the fallback model without delivering", () => {
  const args = retryArgs({ session_key: "agent:main:leo-retry:3", run_model: "huihui_ai/Qwen3.8-abliterated:27b" }, "/tmp/m.txt", 900);
  assert.deepEqual(args, ["agent", "--session-key", "agent:main:leo-retry:3", "--message-file", "/tmp/m.txt",
    "--model", "ollama/huihui_ai/Qwen3.8-abliterated:27b", "--timeout", "900"]);
  assert.ok(!args.includes("--deliver"));
});

test("retry sessions are tool-free", () => {
  assert.equal(isRetrySession("agent:main:leo-retry:3"), true);
  assert.equal(isRetrySession("agent:main:subagent:u"), false);
  assert.equal(RETRY_TOOL_BLOCK.block, true);
});

test("retry end is reported with its outcome", async () => {
  const { calls, call } = recorder(null);
  const item = { session_key: "agent:main:leo-retry:3" };
  await reportRetry(call, item);
  await reportRetry(call, item, new Error("Command timed out"));
  assert.deepEqual(calls.map((c) => c.body.outcome), [undefined, "timeout"]);
});

test("a handoff stays internal while a held chat reply is delivered", () => {
  assert.deepEqual(replayDeliveryArgs({ origin: "handoff" }), []);
  assert.deepEqual(replayDeliveryArgs({ origin: "chat" }), ["--deliver"]);
});

test("a stopped run is done, a failed one goes back in line", () => {
  assert.deepEqual(runEnd({ success: true }), { ok: true, reason: "" });
  assert.deepEqual(runEnd({ success: false, error: undefined }), { ok: true, reason: "stopped" });
  assert.deepEqual(runEnd({ success: false, error: "ollama 500" }), { ok: false, reason: "ollama 500" });
});
