import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export const CATALOG_URL = "https://api.xyzc.net/api/v3/models";
const CACHE_VERSION = 1;

// Only company-approved coding models may be registered. Output limits are
// client safety caps, not claims about unverified model capabilities.
const MODEL_DEFAULTS = {
  "deepseek-v4-pro": { reasoning: true, contextWindow: 1048576, maxTokens: 393216 },
  "deepseek-v4.1-flash": { reasoning: true, contextWindow: 1048576, maxTokens: 393216 },
  "glm-5.3-flash": { reasoning: true, contextWindow: 1048576, maxTokens: 131072 },
  "kimi-k3.1-pro": { reasoning: true, contextWindow: 1048576, maxTokens: 1048576 },
  "minimax-m3": { reasoning: false, contextWindow: 131072, maxTokens: 16384 },
  "minimax-m3.1-flash": { reasoning: false, contextWindow: 131072, maxTokens: 16384 },
  "qwen3.8-flash": { reasoning: true, contextWindow: 131072, maxTokens: 16384 },
  "qwen4-max": { reasoning: true, contextWindow: 131072, maxTokens: 16384 },
} as const;

type ModelId = keyof typeof MODEL_DEFAULTS;
type CatalogRecord = { id: ModelId; contextWindow: number; maxTokens: number };
type CatalogCache = { version: 1; fetchedAt: string; models: CatalogRecord[] };

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function makeModel(id: ModelId, contextWindow: number, maxTokens: number) {
  const defaults = MODEL_DEFAULTS[id];
  return {
    id,
    name: id,
    reasoning: defaults.reasoning,
    ...(id === "deepseek-v4.1-flash" ? { thinkingLevelMap: { max: "max" } } : {}),
    input: ["text" as const],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow,
    maxTokens: Math.min(maxTokens, contextWindow),
  };
}

function defaultModels() {
  return (Object.keys(MODEL_DEFAULTS) as ModelId[]).map((id) => {
    const model = MODEL_DEFAULTS[id];
    return makeModel(id, model.contextWindow, model.maxTokens);
  });
}

// Build both the provider catalog and its compact persisted snapshot from the
// live /models response. Unknown IDs and unapproved models never enter either.
export function modelsFromCatalog(payload: unknown) {
  if (!Array.isArray(payload)) throw new Error("Invalid model catalog");
  const records: CatalogRecord[] = [];
  for (const item of payload) {
    if (!item || typeof item !== "object") throw new Error("Invalid model entry");
    const entry = item as Record<string, unknown>;
    if (typeof entry.id !== "string" || !Object.hasOwn(MODEL_DEFAULTS, entry.id)) continue;
    const id = entry.id as ModelId;
    const defaults = MODEL_DEFAULTS[id];
    let contextWindow = defaults.contextWindow;
    let maxTokens = defaults.maxTokens;
    if (entry.token_limits != null) {
      if (typeof entry.token_limits !== "object" || Array.isArray(entry.token_limits)) {
        throw new Error("Invalid token limits");
      }
      const limits = entry.token_limits as Record<string, unknown>;
      const reportedContext = limits.context_window;
      const reportedOutput = limits.max_output_token_length;
      if (reportedContext != null && !positiveInteger(reportedContext)) {
        throw new Error("Invalid context window");
      }
      if (reportedOutput != null && !positiveInteger(reportedOutput)) {
        throw new Error("Invalid output limit");
      }
      if (reportedContext != null) contextWindow = reportedContext;
      if (reportedOutput != null) maxTokens = reportedOutput;
    }
    records.push({ id, contextWindow, maxTokens: Math.min(maxTokens, contextWindow) });
  }
  return records;
}

export function modelsFromStoredCatalog(stored: unknown) {
  if (!stored || typeof stored !== "object") return undefined;
  const cache = stored as Partial<CatalogCache>;
  if (cache.version !== CACHE_VERSION || typeof cache.fetchedAt !== "string" || !Array.isArray(cache.models)) {
    return undefined;
  }
  const seen = new Set<string>();
  const records: CatalogRecord[] = [];
  for (const item of cache.models) {
    if (!item || typeof item !== "object") return undefined;
    const record = item as Record<string, unknown>;
    if (typeof record.id !== "string" || !Object.hasOwn(MODEL_DEFAULTS, record.id) || seen.has(record.id)) {
      return undefined;
    }
    if (!positiveInteger(record.contextWindow) || !positiveInteger(record.maxTokens) || record.maxTokens > record.contextWindow) {
      return undefined;
    }
    seen.add(record.id);
    records.push({ id: record.id as ModelId, contextWindow: record.contextWindow, maxTokens: record.maxTokens });
  }
  return records.map((record) => makeModel(record.id, record.contextWindow, record.maxTokens));
}

export async function refreshCatalog(
  context: any,
  options: { fetchImpl?: typeof fetch; apiKey?: string } = {},
) {
  const fetchImpl = options.fetchImpl ?? fetch;
  const apiKey = options.apiKey ?? process.env.GZSTV_MAAS_API_KEY;
  const cachedModels = modelsFromStoredCatalog(context.stored);
  try {
    if (!apiKey) throw new Error("Missing GZSTV_MAAS_API_KEY");
    const response = await fetchImpl(CATALOG_URL, {
      method: "GET",
      headers: { Accept: "application/json", Authorization: `Bearer ${apiKey}` },
      signal: context.signal,
    });
    if (!response.ok) throw new Error("Model catalog request failed");
    const body = (await response.json()) as { data?: unknown };
    const records = modelsFromCatalog(body?.data);
    const cache: CatalogCache = { version: CACHE_VERSION, fetchedAt: new Date().toISOString(), models: records };
    try {
      await context.publish({ persist: cache });
    } catch {
      // A failed snapshot write must not discard a valid live catalog.
    }
    return records.map((record) => makeModel(record.id, record.contextWindow, record.maxTokens));
  } catch (error) {
    if (context.signal?.aborted) throw error;
    return cachedModels ?? defaultModels();
  }
}

export default function gzstvMaas(pi: ExtensionAPI) {
  pi.registerProvider("gzstv-maas", {
    name: "GZSTV MaaS",
    baseUrl: "https://api.xyzc.net/api/v3",
    apiKey: "$GZSTV_MAAS_API_KEY",
    api: "openai-completions",
    models: defaultModels(),
    refreshModels: refreshCatalog,
  });
}
