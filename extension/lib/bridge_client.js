// Client for the app's loopback account bridge (Phase 3).
// This module intentionally knows nothing about account sites or the graph.

import { storageGet, storageRemove, storageSet } from "./platform.js";

export const DEFAULT_ENDPOINT = "http://127.0.0.1:48765";
export const BRIDGE_CONFIG_KEY = "bridgeConfig";
export const LAST_RUN_KEY = "lastRunSummary";
export const UNSENT_BATCH_KEY = "unsentBatch";

export function normalizeEndpoint(value) {
  const text = String(value ?? "").trim();
  if (!text) {
    throw new Error("Enter the app address shown in Settings, for example http://127.0.0.1:48765.");
  }
  let url;
  try {
    url = new URL(text);
  } catch {
    throw new Error("Enter a valid app address like http://127.0.0.1:48765.");
  }
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1") {
    throw new Error("The app address must be a local address like http://127.0.0.1:48765.");
  }
  if (!url.port) {
    throw new Error("Include the port shown in the app, for example http://127.0.0.1:48765.");
  }
  if (url.username || url.password) {
    throw new Error("The app address must not contain a username or password.");
  }
  if ((url.pathname !== "/" && url.pathname !== "") || url.search || url.hash) {
    throw new Error("Enter only the app address and port, with no path, query or fragment.");
  }
  return url.origin;
}

export function detectClientLabel() {
  const userAgent = navigator.userAgent || "";
  if (/Edg\//.test(userAgent)) return "Graph Knowledge Edge extension";
  if (/Firefox\//.test(userAgent)) return "Graph Knowledge Firefox extension";
  if (/Chrome\//.test(userAgent)) return "Graph Knowledge Chrome extension";
  return "Graph Knowledge browser extension";
}

async function requestJson(endpoint, path, { method = "GET", body, token, timeoutMs = 5000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;
  try {
    let response;
    try {
      response = await fetch(endpoint + path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        cache: "no-store",
        signal: controller.signal,
      });
    } catch (error) {
      if (error && error.name === "AbortError") {
        throw new Error("The app did not respond in time.");
      }
      throw new Error(`Could not reach the app at ${endpoint}. Is it open?`);
    }
    const text = await response.text();
    let payload = null;
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch {
        throw new Error("The app returned an unexpected response.");
      }
    }
    if (!response.ok) {
      const error = new Error(payload?.error || `The app returned HTTP ${response.status}.`);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload;
  } finally {
    clearTimeout(timer);
  }
}

export async function pairWithApp(endpointInput, codeInput, clientLabel = detectClientLabel()) {
  const endpoint = normalizeEndpoint(endpointInput);
  const code = String(codeInput ?? "").trim();
  if (!code) {
    throw new Error("Enter the pairing code shown in the app.");
  }
  const payload = await requestJson(endpoint, "/v1/pair", {
    method: "POST",
    body: { code, client: clientLabel },
    timeoutMs: 6000,
  });
  if (!payload || typeof payload.token !== "string" || !payload.token) {
    throw new Error("The app did not return a pairing token.");
  }
  return {
    endpoint,
    token: payload.token,
    client: payload.client || clientLabel,
    pairedAt: payload.pairedAt || null,
    protocolVersion: payload.protocolVersion || 1,
  };
}

export async function getAppStatus(config, { timeoutMs = 4500 } = {}) {
  if (!config || !config.endpoint || !config.token) {
    throw new Error("This browser is not paired with the app.");
  }
  const endpoint = normalizeEndpoint(config.endpoint);
  return requestJson(endpoint, "/v1/status", {
    token: config.token,
    timeoutMs,
  });
}

export async function deliverBatch(config, batch, { timeoutMs = 60000 } = {}) {
  if (!config || !config.endpoint || !config.token) {
    throw new Error("This browser is not paired with the app.");
  }
  const endpoint = normalizeEndpoint(config.endpoint);
  const payload = await requestJson(endpoint, "/v1/batches", {
    method: "POST",
    body: batch,
    token: config.token,
    timeoutMs,
  });
  if (!payload || !payload.accepted) {
    throw new Error("The app did not accept the batch.");
  }
  return payload;
}

export async function loadBridgeConfig() {
  const values = await storageGet(BRIDGE_CONFIG_KEY);
  const config = values?.[BRIDGE_CONFIG_KEY];
  if (!config || typeof config !== "object") return null;
  if (!config.endpoint || !config.token) return null;
  return config;
}

export async function saveBridgeConfig(config) {
  await storageSet({ [BRIDGE_CONFIG_KEY]: config });
}

export async function clearBridgeConfig() {
  await storageRemove(BRIDGE_CONFIG_KEY);
}

export async function saveLastRunSummary(summary) {
  await storageSet({ [LAST_RUN_KEY]: summary });
}

export async function loadLastRunSummary() {
  const values = await storageGet(LAST_RUN_KEY);
  return values?.[LAST_RUN_KEY] || null;
}

export async function saveUnsentBatch(batch) {
  await storageSet({
    [UNSENT_BATCH_KEY]: { batch, savedAt: new Date().toISOString() },
  });
}

export async function loadUnsentBatch() {
  const values = await storageGet(UNSENT_BATCH_KEY);
  const entry = values?.[UNSENT_BATCH_KEY];
  if (!entry || typeof entry !== "object" || !entry.batch) return null;
  return entry;
}

export async function clearUnsentBatch() {
  await storageRemove(UNSENT_BATCH_KEY);
}
