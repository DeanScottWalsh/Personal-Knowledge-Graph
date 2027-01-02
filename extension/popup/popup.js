import { api } from "../lib/platform.js";
import {
  DEFAULT_ENDPOINT,
  clearBridgeConfig,
  detectClientLabel,
  getAppStatus,
  loadBridgeConfig,
  loadLastRunSummary,
  pairWithApp,
  saveBridgeConfig,
} from "../lib/bridge_client.js";

const elements = {
  pill: document.getElementById("connection-pill"),
  status: document.getElementById("connection-status"),
  form: document.getElementById("pair-form"),
  endpoint: document.getElementById("endpoint"),
  code: document.getElementById("pair-code"),
  pairButton: document.getElementById("pair-button"),
  message: document.getElementById("popup-message"),
  pairedActions: document.getElementById("paired-actions"),
  openRunner: document.getElementById("open-runner"),
  togglePair: document.getElementById("toggle-pair"),
  forget: document.getElementById("forget-pairing"),
  lastRunCard: document.getElementById("last-run-card"),
  lastRunStatus: document.getElementById("last-run-status"),
  lastRunDetail: document.getElementById("last-run-detail"),
  lastRunDelivery: document.getElementById("last-run-delivery"),
};

let config = null;
let formVisible = true;
let busy = false;

function setPill(text, state) {
  elements.pill.textContent = text;
  elements.pill.dataset.state = state;
}

function showMessage(text, kind = "info") {
  if (!text) {
    elements.message.hidden = true;
    elements.message.textContent = "";
    return;
  }
  elements.message.hidden = false;
  elements.message.dataset.kind = kind;
  elements.message.textContent = text;
}

function render() {
  const paired = Boolean(config && config.endpoint && config.token);
  const showForm = !paired || formVisible;
  elements.form.hidden = !showForm;
  elements.pairedActions.hidden = !paired;
  elements.togglePair.hidden = !paired || formVisible;
  elements.forget.hidden = !config;
  elements.pairButton.disabled = busy;
  elements.pairButton.textContent = busy ? "Pairing..." : "Pair with app";
  elements.openRunner.disabled = busy;
  if (showForm) {
    if (!elements.endpoint.value) {
      elements.endpoint.value = config?.endpoint || DEFAULT_ENDPOINT;
    }
  }
}

async function checkConnection() {
  if (!config) {
    setPill("Not paired", "unpaired");
    elements.status.textContent =
      "Create a pairing code in the app, then enter it here with the app address shown in Settings.";
    formVisible = true;
    render();
    return false;
  }
  setPill("Checking", "checking");
  elements.status.textContent = `Checking ${config.endpoint}...`;
  try {
    const status = await getAppStatus(config);
    if (status.authenticated && status.paired) {
      setPill("Paired", "paired");
      elements.status.textContent = `Connected to the app at ${config.endpoint}.`;
      formVisible = false;
      render();
      return true;
    }
    setPill("Revoked", "revoked");
    elements.status.textContent =
      "The app does not accept this pairing. Create a new pairing code in the app and pair again.";
    formVisible = false;
    render();
    return false;
  } catch (error) {
    if (error?.status === 401) {
      setPill("Revoked", "revoked");
      elements.status.textContent =
        "The app no longer accepts this pairing. Create a new pairing code in the app and pair again.";
    } else {
      setPill("App offline", "offline");
      elements.status.textContent =
        `${error?.message || "Could not reach the app."} The saved pairing was kept.`;
    }
    formVisible = false;
    render();
    return false;
  }
}

async function renderLastRun() {
  let summary = null;
  try {
    summary = await loadLastRunSummary();
  } catch {
    summary = null;
  }
  if (!summary) {
    elements.lastRunCard.hidden = true;
    return;
  }
  elements.lastRunCard.hidden = false;
  const labels = {
    complete: "Complete",
    partial: "Partial",
    failed: "Failed",
  };
  const coverageStatus = summary.coverageStatus || "failed";
  elements.lastRunStatus.dataset.status = coverageStatus;
  elements.lastRunStatus.textContent = `${labels[coverageStatus] || coverageStatus}: ${summary.flowLabel || summary.flowId || "Run"}`;
  const details = [];
  if (Number.isFinite(summary.pagesVisited)) details.push(`${summary.pagesVisited} page${summary.pagesVisited === 1 ? "" : "s"}`);
  if (Number.isFinite(summary.resourceCount)) {
    details.push(`${summary.resourceCount} resource${summary.resourceCount === 1 ? "" : "s"}`);
  }
  if (summary.stopReason) details.push(summary.stopReason);
  if (summary.finishedAt) {
    const when = new Date(summary.finishedAt);
    if (!Number.isNaN(when.getTime())) details.push(`finished ${when.toLocaleString()}`);
  }
  elements.lastRunDetail.textContent = details.join(" · ");

  if (summary.batchFlow) {
    let state = summary.deliveryState || "skipped";
    let text;
    if (state === "accepted") {
      text = "Sent to the app. Open the Data tab and click Review to import it.";
    } else if (state === "saved") {
      text = "Saved as a batch file in your browser's Downloads folder. In the app use Settings → Import batch file..., then Review in the Data tab.";
    } else if (state === "failed") {
      text = summary.hasBatch
        ? "Not sent to the app. Open the runner to retry or save the batch file (it is kept there until sent or saved)."
        : "Not sent to the app. Open the runner for the reason, then run the flow again.";
    } else {
      text = "No batch was sent. Open the runner log for the reason, then start a new run.";
    }
    elements.lastRunDelivery.hidden = false;
    elements.lastRunDelivery.dataset.state = state;
    elements.lastRunDelivery.textContent = text;
  } else {
    elements.lastRunDelivery.hidden = true;
    elements.lastRunDelivery.textContent = "";
    delete elements.lastRunDelivery.dataset.state;
  }
}

async function openRunner() {
  const runnerUrl = api.runtime.getURL("runner/runner.html");
  const version = encodeURIComponent(api.runtime.getManifest().version);
  const versionedUrl = `${runnerUrl}?v=${version}`;
  const tabs = await api.tabs.query({});
  const existing = tabs.find((tab) => typeof tab.url === "string" && tab.url.startsWith(runnerUrl));
  if (existing && existing.id !== undefined) {
    // A tab left open from an older extension version can keep running stale
    // scripts after the extension is reloaded. Reload it once for this version.
    const hasCurrentVersion = typeof existing.url === "string"
      && new URL(existing.url).searchParams.get("v") === api.runtime.getManifest().version;
    if (!hasCurrentVersion) {
      await api.tabs.update(existing.id, { url: versionedUrl, active: true });
    } else {
      await api.tabs.update(existing.id, { active: true });
    }
    if (existing.windowId !== undefined) {
      try {
        await api.windows.update(existing.windowId, { focused: true });
      } catch {
        // The tab is already active; focus is best effort.
      }
    }
    return;
  }
  await api.tabs.create({ url: versionedUrl });
}

elements.form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy) return;
  busy = true;
  showMessage("");
  render();
  try {
    const newConfig = await pairWithApp(elements.endpoint.value, elements.code.value, detectClientLabel());
    await saveBridgeConfig(newConfig);
    config = newConfig;
    elements.code.value = "";
    elements.endpoint.value = config.endpoint;
    formVisible = false;
    busy = false;
    await checkConnection();
    showMessage("Paired with the app. Open the import runner when you are ready.", "success");
  } catch (error) {
    busy = false;
    render();
    showMessage(error?.message || "Could not pair with the app.", "error");
  }
});

elements.togglePair.addEventListener("click", () => {
  formVisible = true;
  if (config?.endpoint) elements.endpoint.value = config.endpoint;
  elements.code.value = "";
  showMessage("");
  render();
  elements.code.focus();
});

elements.forget.addEventListener("click", async () => {
  if (!window.confirm("Forget the saved pairing in this browser? The app keeps its pairing until you revoke it there.")) {
    return;
  }
  await clearBridgeConfig();
  config = null;
  formVisible = true;
  elements.code.value = "";
  elements.endpoint.value = DEFAULT_ENDPOINT;
  render();
  await checkConnection();
  showMessage("Forgot the pairing in this browser. Revoke it in the app too if you want to invalidate the token.", "warning");
});

elements.openRunner.addEventListener("click", async () => {
  try {
    await openRunner();
  } catch (error) {
    showMessage(error?.message || "Could not open the import runner.", "error");
  }
});

async function init() {
  elements.endpoint.value = DEFAULT_ENDPOINT;
  try {
    config = await loadBridgeConfig();
  } catch {
    config = null;
  }
  formVisible = !config;
  if (config?.endpoint) elements.endpoint.value = config.endpoint;
  render();
  await Promise.all([checkConnection(), renderLastRun()]);
}

init();
