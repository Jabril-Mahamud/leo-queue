// Controlled delegation (docs/delegation.md): every sessions_spawn a parent makes is admitted by
// leo-queue first, and the child's launch and end are reported back. OpenClaw still runs the
// child; the service only says admit/refuse, clamps the run timeout and keeps the record.
// Fails open like the rest of the plugin: a down service means spawns run as they did before.
import { randomUUID } from "node:crypto";

export const SPAWN_TOOL = "sessions_spawn";

const str = (v) => (typeof v === "string" && v ? v : undefined);

// The service speaks plain Ollama ids; only OpenRouter (offload) ones carry their provider
export const modelRef = (model) => (model.startsWith("openrouter/") ? model : `ollama/${model}`);
export const providerModel = (model) => {
  const [providerOverride, ...rest] = modelRef(model).split("/");
  return { providerOverride, modelOverride: rest.join("/") };
};

// Both register() copies see the same call: one key, one child. Without a call id there's nothing
// to dedupe on, and a shared fallback key would fold every spawn into the first one
const idempotencyKey = (event, ctx) => {
  const id = event.toolCallId ?? ctx.toolCallId;
  return id ? `${event.runId ?? ctx.runId}:${id}` : `nocall:${randomUUID()}`;
};

// before_tool_call: undefined lets the call through untouched
export const spawnGate = (call, log) => async (event, ctx = {}) => {
  if (event.toolName !== SPAWN_TOOL || !ctx.sessionKey) return;
  const p = event.params ?? {};
  try {
    const d = await call("POST", "/children", {
      parent_session_key: ctx.sessionKey,
      idempotency_key: idempotencyKey(event, ctx),
      task: String(p.task ?? ""),
      label: str(p.label),
      task_name: str(p.taskName),
      model: str(p.model),
      run_timeout_s: Number.isInteger(p.runTimeoutSeconds) ? p.runTimeoutSeconds : undefined,
    });
    log.info(`[leo-queue] spawn ${d.action} job=${d.job_id} child=${d.child_id} model=${d.model} session=${ctx.sessionKey} reason="${d.reason}"`);
    if (d.action !== "admit") return { block: true, blockReason: `leo-queue refused this delegation: ${d.reason}. Do the work yourself or tell the user.` };
    // The service picks the worker: the judge's choice, the loaded model, or an offload twin
    return { params: { ...p, runTimeoutSeconds: d.run_timeout_s, ...(d.model ? { model: modelRef(d.model) } : {}) } };
  } catch (err) {
    log.warn(`[leo-queue] spawn gate failed open: ${err}`);
  }
};

export const onSpawned = (call, log) => async (event, ctx = {}) => {
  if (!ctx.requesterSessionKey) return;
  try {
    await call("POST", "/children/spawned", {
      parent_session_key: ctx.requesterSessionKey,
      child_session_key: event.childSessionKey,
      label: str(event.label),
      run_id: str(event.runId),
    });
  } catch (err) {
    log.warn(`[leo-queue] subagent_spawned report failed: ${err}`);
  }
};

// ACP children come through sessions_spawn too, so they end here like native ones
export const onEnded = (call, log) => async (event) => {
  try {
    const child = await call("POST", "/children/ended", {
      child_session_key: event.targetSessionKey,
      outcome: event.outcome ?? (event.error ? "error" : "ok"),
      error: String(event.error ?? "").slice(0, 500),
    });
    if (child) log.info(`[leo-queue] child ${child.status} child=${child.id} job=${child.job_id}`);
  } catch (err) {
    log.warn(`[leo-queue] subagent_ended report failed: ${err}`);
  }
};

// Mutiny: the service classifies a child's final answer and may reassign the task to another worker,
// which the drain runs in a session of its own (agent:<id>:leo-retry:<child id>).
const CHILD_SESSION = /:subagent:|:leo-retry:/;
export const isRetrySession = (sessionKey) => typeof sessionKey === "string" && sessionKey.includes(":leo-retry:");

// before_agent_finalize: report and never change the answer (no revise, no rewording)
export const onFinal = (call, log) => async (event, ctx = {}) => {
  const sessionKey = event.sessionKey ?? ctx.sessionKey;
  if (!CHILD_SESSION.test(sessionKey ?? "")) return;
  // OpenRouter ids have a slash of their own (qwen/qwen3.8-27b), so check for the provider, not a slash
  const model = event.provider && event.model && !event.model.startsWith(`${event.provider}/`) ? `${event.provider}/${event.model}` : event.model;
  try {
    const child = await call("POST", "/children/final", {
      child_session_key: sessionKey,
      model: str(model),
      text: String(event.lastAssistantMessage ?? "").slice(0, 4000),
    });
    if (child?.refusal && child.refusal !== "none") log.info(`[leo-queue] child=${child.id} refusal=${child.refusal} final="${child.final}"`);
  } catch (err) {
    log.warn(`[leo-queue] before_agent_finalize report failed: ${err}`);
  }
};

// A retry never gets more than the child that refused: no tools at all, so no tool policy to get around
export const RETRY_TOOL_BLOCK = { block: true, blockReason: "Refused: this is a tool-free retry of a delegated task. Answer from what the task says." };

// The exact task, on the next worker, with no --deliver: the result goes back through the service
export const retryArgs = (item, file, timeoutS) =>
  ["agent", "--session-key", item.session_key, "--message-file", file, "--model", modelRef(item.run_model), "--timeout", String(timeoutS)];

export const reportRetry = (call, item, err) =>
  call("POST", "/children/ended", err
    ? { child_session_key: item.session_key, outcome: /timed? ?out/i.test(String(err)) ? "timeout" : "error", error: String(err).slice(-500) }
    : { child_session_key: item.session_key });

// Parent handoffs stay inside the parent session; only held user turns deliver back to their channel
export const replayDeliveryArgs = (item) => item.origin === "handoff" ? [] : ["--deliver"];

// A stopped run (/stop, or /new over a live turn) ends with success=false and no error. Reported as a
// failure it goes back in line, and the drain answers a message the user already cancelled.
export const runEnd = (event) => {
  if (event.success) return { ok: true, reason: "" };
  if (!event.error) return { ok: true, reason: "stopped" };
  return { ok: false, reason: String(event.error).slice(0, 500) };
};
