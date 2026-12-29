import assert from "node:assert/strict";
import test from "node:test";
import { CATALOG_URL, modelsFromCatalog, modelsFromStoredCatalog, refreshCatalog } from "./index.ts";

const approved = [
  "deepseek-v4-pro",
  "deepseek-v4.1-flash",
  "glm-5.3-flash",
  "kimi-k3.1-pro",
  "minimax-m3",
  "minimax-m3.1-flash",
  "qwen3.8-flash",
  "qwen4-max",
];

function response(data, status = 200) {
  return new Response(JSON.stringify({ data }), { status, headers: { "Content-Type": "application/json" } });
}

function context(stored) {
  let persisted;
  const controller = new AbortController();
  return {
    signal: controller.signal,
    stored,
    persisted: () => persisted,
    publish: async ({ persist }) => {
      persisted = persist;
      return true;
    },
    controller,
  };
}

test("keeps the exact eight-model allowlist and reported limits", () => {
  const records = modelsFromCatalog([
    { id: "deepseek-v4.1-flash", token_limits: { context_window: 1048576, max_output_token_length: 393216 } },
    { id: "minimax-m3", token_limits: null },
    { id: "deepseek-v4.1-flash-unauthorized" },
  ]);
  assert.deepEqual(records, [
    { id: "deepseek-v4.1-flash", contextWindow: 1048576, maxTokens: 393216 },
    { id: "minimax-m3", contextWindow: 131072, maxTokens: 16384 },
  ]);
  assert.throws(() => modelsFromCatalog({}));
  assert.throws(() => modelsFromCatalog([{ id: "qwen4-max", token_limits: { context_window: -1 } }]));
  assert.throws(() => modelsFromCatalog([{ id: "deepseek-v4.1-flash", token_limits: { context_window: 0, max_output_token_length: 100 } }]));
});

test("successful refresh persists only compact whitelist metadata and reuses it offline", async () => {
  const ctx = context(undefined);
  let requests = 0;
  const fetchImpl = async (url, init) => {
    requests += 1;
    assert.equal(url, CATALOG_URL);
    assert.equal(init.method, "GET");
    assert.equal(init.headers.Authorization, "Bearer test-key");
    assert.equal(init.signal, ctx.signal);
    return response([
      { id: "deepseek-v4-pro", token_limits: { context_window: 1048576, max_output_token_length: 393216 } },
      { id: "qwen4-max", token_limits: null },
      { id: "qwen4-max-unauthorized" },
    ]);
  };
  const fresh = await refreshCatalog(ctx, { fetchImpl, apiKey: "test-key" });
  assert.deepEqual(fresh.map((model) => model.id), ["deepseek-v4-pro", "qwen4-max"]);
  assert.equal(fresh[0].contextWindow, 1048576);
  assert.deepEqual(ctx.persisted().models, [
    { id: "deepseek-v4-pro", contextWindow: 1048576, maxTokens: 393216 },
    { id: "qwen4-max", contextWindow: 131072, maxTokens: 16384 },
  ]);
  assert.equal(ctx.persisted().version, 1);
  assert.equal(typeof ctx.persisted().fetchedAt, "string");
  assert.ok(!JSON.stringify(ctx.persisted()).includes("unauthorized"));

  const offline = context(ctx.persisted());
  const stale = await refreshCatalog(offline, {
    fetchImpl: async () => { throw new Error("offline"); },
    apiKey: "test-key",
  });
  assert.deepEqual(stale, fresh);
  assert.equal(offline.persisted(), undefined);
  assert.equal(requests, 1);
});

test("failed, malformed, or keyless refresh falls back to the approved defaults without serving", async () => {
  for (const fetchImpl of [
    async () => { throw new Error("offline"); },
    async () => response([], 503),
    async () => response({ unexpected: true }),
  ]) {
    const ctx = context(undefined);
    const models = await refreshCatalog(ctx, { fetchImpl, apiKey: "test-key" });
    assert.deepEqual(models.map((model) => model.id), approved);
    assert.equal(ctx.persisted(), undefined);
  }
  let called = false;
  const keyless = context(undefined);
  const models = await refreshCatalog(keyless, {
    fetchImpl: async () => { called = true; return response([]); },
    apiKey: "",
  });
  assert.equal(called, false);
  assert.deepEqual(models.map((model) => model.id), approved);
});

test("rejects poisoned cache and keeps capability flags verified", async () => {
  assert.equal(modelsFromStoredCatalog({ version: 1, fetchedAt: "x", models: [{ id: "qwen4-max", contextWindow: 10, maxTokens: 11 }] }), undefined);
  assert.equal(modelsFromStoredCatalog({ version: 1, fetchedAt: "x", models: [{ id: "unapproved", contextWindow: 10, maxTokens: 2 }] }), undefined);
  const ctx = context({ version: 1, fetchedAt: "x", models: [{ id: "qwen4-max", contextWindow: 10, maxTokens: 11 }] });
  const models = await refreshCatalog(ctx, { fetchImpl: async () => { throw new Error("offline"); }, apiKey: "test-key" });
  assert.deepEqual(models.map((model) => model.id), approved);
  for (const model of models) {
    assert.deepEqual(model.thinkingLevelMap, model.id === "deepseek-v4.1-flash" ? { max: "max" } : undefined);
    assert.deepEqual(model.input, ["text"]);
    assert.deepEqual(model.cost, { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 });
  }
  assert.equal(models.find((model) => model.id === "deepseek-v4-pro").reasoning, true);
  assert.equal(models.find((model) => model.id === "minimax-m3").reasoning, false);
});

test("publish failure does not discard fresh models and cancellation stays aborted", async () => {
  const ctx = context(undefined);
  ctx.publish = async () => { throw new Error("disk full"); };
  const fresh = await refreshCatalog(ctx, {
    fetchImpl: async () => response([{ id: "qwen3.8-flash", token_limits: null }]),
    apiKey: "test-key",
  });
  assert.deepEqual(fresh.map((model) => model.id), ["qwen3.8-flash"]);

  const cancelled = context(undefined);
  cancelled.controller.abort();
  await assert.rejects(
    refreshCatalog(cancelled, {
      fetchImpl: async () => { throw new DOMException("aborted", "AbortError"); },
      apiKey: "test-key",
    }),
    (error) => error.name === "AbortError",
  );
  assert.equal(cancelled.persisted(), undefined);
});
