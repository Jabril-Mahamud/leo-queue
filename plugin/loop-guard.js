// Refuses a tool call Leo has already made, with the same arguments, MAX_SAME times in one run.
// OpenClaw's own loop detection only blocks on identical *results*; a command whose output
// differs a little each time (timestamps) only ever gets a warning, and on 2026-12-10 Leo ran one
// 30+ times until his context overflowed (17 min of the 27b at full GPU, no reply).
const MAX_SAME = 5; // the 6th identical call is refused
const MAX_REFUSALS = 3; // after that, every tool call in the run is refused, so he has to answer
const TTL_MS = 60 * 60 * 1000;
// Polling a background process with the same arguments is how that tool works
const EXEMPT = new Set(["process"]);

// Key order must not matter: {a,b} and {b,a} are the same call
const stable = (value) =>
  JSON.stringify(value, (_k, v) =>
    v && typeof v === "object" && !Array.isArray(v) ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, v[k]])) : v);

const SAME = (tool) =>
  `Refused: you've already made this exact ${tool} call ${MAX_SAME} times this turn, and running it again won't go differently. ` +
  "Don't retry it. Tell the user what you tried, what failed, and what you'd need instead.";
const ALL =
  "Refused: tools are off for the rest of this turn after repeated retries. Reply to the user now with what you found and what failed.";

export const loopGuard = (runs = new Map(), now = Date.now) => (event, ctx = {}) => {
  const runId = event.runId ?? ctx.runId;
  if (!runId || EXEMPT.has(event.toolName)) return;
  const t = now();
  for (const [id, r] of runs) if (t - r.at > TTL_MS) runs.delete(id);
  let r = runs.get(runId);
  if (!r) runs.set(runId, (r = { at: t, counts: new Map(), seen: new Set(), refused: 0 }));
  // register() runs twice per gateway, so a call can reach two copies of this handler
  if (event.toolCallId) {
    if (r.seen.has(event.toolCallId)) return;
    r.seen.add(event.toolCallId);
  }
  if (r.refused >= MAX_REFUSALS) return { block: true, blockReason: ALL };
  const key = `${event.toolName}:${stable(event.params ?? {})}`;
  const n = (r.counts.get(key) ?? 0) + 1;
  r.counts.set(key, n);
  if (n <= MAX_SAME) return;
  r.refused += 1;
  return { block: true, blockReason: SAME(event.toolName) };
};
