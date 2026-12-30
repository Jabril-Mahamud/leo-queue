import assert from "node:assert/strict";
import { test } from "node:test";

import { onStop } from "./stop.js";

const log = { info() {}, warn() {} };
const CHAT = "agent:main:discord:channel:155";
const ITEMS = {
  queued: [],
  waiting: [{ id: 1, session_key: CHAT }, { id: 2, session_key: "agent:main:discord:channel:999" }, { id: 3, session_key: "agent:main:cron:155" }],
  running: [{ id: 4, session_key: CHAT }],
};
const stop = async (event, ctx) => {
  const patched = [];
  const call = async (method, path, body) => {
    if (method === "GET") return ITEMS[path.split("=")[1]];
    patched.push([path, body]);
  };
  await onStop(call, log, () => new Date(0))(event, ctx);
  return patched;
};
const PATCHED = [1, 4].map((id) => [`/items/${id}`, { expires_at: "1970-01-01T00:00:00.000Z" }]);

test("a slash /stop expires only its own chat's items", async () => {
  const ctx = { channelId: "discord", conversationId: "channel:155" };
  assert.deepEqual(await stop({ content: "/stop", sessionKey: "agent:main:discord:slash:398" }, ctx), PATCHED);
});

test("a typed stop matches on the session", async () => {
  assert.deepEqual(await stop({ content: "Stop!", sessionKey: CHAT }, { channelId: "discord" }), PATCHED);
});

test("a message that mentions stop clears nothing", async () => {
  assert.deepEqual(await stop({ content: "stop the torrent", sessionKey: CHAT }, { channelId: "discord" }), []);
});

test("a queue that's down doesn't throw", async () => {
  await onStop(async () => { throw new Error("down"); }, log)({ content: "/stop", sessionKey: CHAT }, {});
});
