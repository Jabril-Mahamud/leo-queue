import assert from "node:assert/strict";
import { test } from "node:test";

import plugin from "./index.js";

const DEFAULT = { providerOverride: "ollama", modelOverride: "huihui_ai/Qwen3.8-abliterated:27b" };
const MODELS = [{ id: "huihui_ai/Qwen3.8-abliterated:27b" }, { id: "small:latest" }];

const resolve = async (ctx, { models = MODELS, runModel = null } = {}) => {
  const hooks = {};
  plugin.register({
    pluginConfig: { url: "http://queue.test" },
    logger: { info() {}, warn() {} },
    runtime: { config: { current: () => ({ models: { providers: { ollama: { models } } } }) } },
    on: (name, fn) => (hooks[name] = fn),
    registerService() {},
  });
  const realFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    if (runModel instanceof Error) throw runModel;
    return new Response(JSON.stringify({ run_model: runModel }));
  };
  try {
    return await hooks.before_model_resolve({}, { sessionKey: "s", modelProviderId: "ollama", ...ctx });
  } finally {
    globalThis.fetch = realFetch;
  }
};

test("a pin to a removed model runs on the default", async () => {
  assert.deepEqual(await resolve({ modelId: "gone:30b" }), DEFAULT);
});

test("a pin to a removed model runs on the default when the service is down", async () => {
  assert.deepEqual(await resolve({ modelId: "gone:30b" }, { runModel: new Error("down") }), DEFAULT);
});

test("a pin to a removed model still takes the queue's pick", async () => {
  assert.deepEqual(await resolve({ modelId: "gone:30b" }, { runModel: "small:latest" }), { providerOverride: "ollama", modelOverride: "small:latest" });
});

test("a pin that still works is left alone", async () => {
  for (const modelId of ["small:latest", "small"]) assert.equal(await resolve({ modelId }), undefined);
  assert.equal(await resolve({ modelProviderId: "openrouter", modelId: "x/y" }), undefined);
});

test("no model list to check against: the pin is left alone", async () => {
  assert.equal(await resolve({ modelId: "gone:30b" }, { models: [] }), undefined);
});

test("no pin: the default stands", async () => {
  assert.equal(await resolve({ modelId: DEFAULT.modelOverride }), undefined);
});
