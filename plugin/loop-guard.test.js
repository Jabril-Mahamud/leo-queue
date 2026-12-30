import assert from "node:assert/strict";
import { test } from "node:test";

import { loopGuard } from "./loop-guard.js";

const call = (guard, i, { runId = "r1", toolName = "exec", params = { command: "gog sheets get x" } } = {}) =>
  guard({ runId, toolName, params, toolCallId: `${runId}-${i}` }, {});

test("allows five identical calls and refuses the sixth", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 5; i++) assert.equal(call(guard, i), undefined);
  assert.equal(call(guard, 6).block, true);
});

test("argument key order doesn't make a call different", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 5; i++) call(guard, i, { params: { command: "ls", workdir: "/tmp" } });
  assert.equal(call(guard, 6, { params: { workdir: "/tmp", command: "ls" } }).block, true);
});

test("different arguments and other runs are counted apart", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 5; i++) call(guard, i);
  assert.equal(call(guard, 6, { params: { command: "ls" } }), undefined);
  assert.equal(call(guard, 7, { runId: "r2" }), undefined);
});

test("after three refusals every tool is refused, so the run has to answer", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 8; i++) call(guard, i);
  assert.match(call(guard, 9, { toolName: "web_fetch", params: { url: "u" } }).blockReason, /tools are off/);
});

test("the same tool call seen by both register() copies counts once", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 5; i++) {
    call(guard, i);
    assert.equal(call(guard, i), undefined);
  }
  assert.equal(call(guard, 6).block, true);
});

test("process polling and calls without a run id are never refused", () => {
  const guard = loopGuard();
  for (let i = 1; i <= 10; i++) assert.equal(call(guard, i, { toolName: "process", params: { action: "poll" } }), undefined);
  for (let i = 1; i <= 10; i++) assert.equal(guard({ toolName: "exec", params: {} }, {}), undefined);
});

test("runs older than an hour are forgotten", () => {
  let t = 0;
  const runs = new Map();
  const guard = loopGuard(runs, () => t);
  call(guard, 1);
  t = 2 * 60 * 60 * 1000;
  call(guard, 2, { runId: "r2" });
  assert.deepEqual([...runs.keys()], ["r2"]);
});
