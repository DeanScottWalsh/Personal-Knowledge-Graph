// Shared WebExtension entry point. Firefox exposes browser.*; Chromium exposes
// chrome.*. Both return Promises for these MV3 APIs when no callback is given.
export const api = globalThis.browser ?? globalThis.chrome;

if (!api) {
  throw new Error("This page must run as a browser extension.");
}

export async function storageGet(keys) {
  return api.storage.local.get(keys);
}

export async function storageSet(values) {
  return api.storage.local.set(values);
}

export async function storageRemove(keys) {
  return api.storage.local.remove(keys);
}
