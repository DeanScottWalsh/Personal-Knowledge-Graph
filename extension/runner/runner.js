import { api } from "../lib/platform.js";
import {
  clearUnsentBatch,
  deliverBatch,
  getAppStatus,
  loadBridgeConfig,
  loadLastRunSummary,
  loadUnsentBatch,
  saveLastRunSummary,
  saveUnsentBatch,
} from "../lib/bridge_client.js";
import { buildBatchFromResult } from "../lib/batch.js";
import { RunController } from "../lib/runner_core.js";
import { DEFAULT_FIXTURE_BASE, TEST_FLOW } from "../lib/test_flow.js";
import {
  DEFAULT_PAGE_LIMIT,
  NETFLIX_VIEWING_HISTORY_FLOW,
  PAGE_LIMIT_STEP,
  createNetflixSite,
  makeNetflixViewingHistoryFlow,
} from "../lib/netflix_flow.js";
import {
  AMAZON_ORDERS_FLOW,
  DEFAULT_ORDERS_PAGE_LIMIT,
  createAmazonSite,
  makeAmazonOrdersFlow,
} from "../lib/amazon_flow.js";
import {
  AMAZON_PRIME_HISTORY_FLOW,
  DEFAULT_PRIME_HISTORY_ITEM_LIMIT,
  createPrimeVideoSite,
  makeAmazonPrimeHistoryFlow,
} from "../lib/prime_flow.js";
import {
  AMAZON_LISTS_FLOW,
  DEFAULT_LIST_PAGE_LIMIT,
  createAmazonListsSite,
  makeAmazonListsFlow,
} from "../lib/amazon_lists_flow.js";

const elements = {
  runStatus: document.getElementById("run-status"),
  connectionStatus: document.getElementById("connection-status"),
  connectionPill: document.getElementById("connection-pill"),
  flowOptions: document.getElementById("flow-options"),
  flowLabel: document.getElementById("flow-label"),
  flowDescription: document.getElementById("flow-description"),
  flowNote: document.getElementById("flow-note"),
  start: document.getElementById("start-button"),
  pause: document.getElementById("pause-button"),
  resume: document.getElementById("resume-button"),
  resumeAll: document.getElementById("resume-all-button"),
  stop: document.getElementById("stop-button"),
  pauseBanner: document.getElementById("pause-banner"),
  pauseTitle: document.getElementById("pause-title"),
  pauseMessage: document.getElementById("pause-message"),
  progressMessage: document.getElementById("progress-message"),
  progressPages: document.getElementById("progress-pages"),
  pagesVisited: document.getElementById("pages-visited"),
  recordsRead: document.getElementById("records-read"),
  logList: document.getElementById("log-list"),
  resultCard: document.getElementById("result-card"),
  resultStatus: document.getElementById("result-status"),
  resultFlow: document.getElementById("result-flow"),
  resultCoverageStatus: document.getElementById("result-coverage-status"),
  resultStopReason: document.getElementById("result-stop-reason"),
  resultWarnings: document.getElementById("result-warnings"),
  resultResources: document.getElementById("result-resources"),
  resultInteractions: document.getElementById("result-interactions"),
  resultStarted: document.getElementById("result-started"),
  resultFinished: document.getElementById("result-finished"),
  coverageJson: document.getElementById("coverage-json"),
  deliveryCard: document.getElementById("delivery-card"),
  deliveryPill: document.getElementById("delivery-pill"),
  deliveryMessage: document.getElementById("delivery-message"),
  retryDelivery: document.getElementById("retry-delivery-button"),
  saveBatch: document.getElementById("save-batch-button"),
};

const ACTIVE_STATUSES = ["running", "pausing", "paused", "stopping"];

function readOptions() {
  const params = new URLSearchParams(window.location.search);

  let fixtureBase = DEFAULT_FIXTURE_BASE;
  if (params.has("fixtureBase")) {
    try {
      const candidate = new URL(params.get("fixtureBase"));
      if (
        candidate.protocol === "http:"
        && candidate.hostname === "127.0.0.1"
        && !candidate.username
        && !candidate.password
      ) {
        fixtureBase = candidate.href.replace(/\/+$/, "");
      }
    } catch {
      fixtureBase = DEFAULT_FIXTURE_BASE;
    }
  }

  const requestedMode = params.get("fixtureMode") || "auto";
  const fixtureMode = ["auto", "manual", "unexpected", "blocked"].includes(requestedMode)
    ? requestedMode : "auto";

  let netflixFixtureBase = null;
  if (params.has("netflixFixtureBase")) {
    try {
      const candidate = new URL(params.get("netflixFixtureBase"));
      if (
        candidate.protocol === "http:"
        && candidate.hostname === "127.0.0.1"
        && !candidate.username
        && !candidate.password
        && (candidate.pathname === "/" || candidate.pathname === "")
      ) {
        netflixFixtureBase = candidate.origin;
      }
    } catch {
      netflixFixtureBase = null;
    }
  }

  let amazonFixtureBase = null;
  if (params.has("amazonFixtureBase")) {
    try {
      const candidate = new URL(params.get("amazonFixtureBase"));
      if (
        candidate.protocol === "http:"
        && candidate.hostname === "127.0.0.1"
        && !candidate.username
        && !candidate.password
        && (candidate.pathname === "/" || candidate.pathname === "")
      ) {
        amazonFixtureBase = candidate.origin;
      }
    } catch {
      amazonFixtureBase = null;
    }
  }

  let primeFixtureBase = null;
  if (params.has("primeFixtureBase")) {
    try {
      const candidate = new URL(params.get("primeFixtureBase"));
      if (
        candidate.protocol === "http:"
        && candidate.hostname === "127.0.0.1"
        && !candidate.username
        && !candidate.password
        && (candidate.pathname === "/" || candidate.pathname === "")
      ) {
        primeFixtureBase = candidate.origin;
      }
    } catch {
      primeFixtureBase = null;
    }
  }

  let listsFixtureBase = null;
  if (params.has("listsFixtureBase")) {
    try {
      const candidate = new URL(params.get("listsFixtureBase"));
      if (
        candidate.protocol === "http:"
        && candidate.hostname === "127.0.0.1"
        && !candidate.username
        && !candidate.password
        && (candidate.pathname === "/" || candidate.pathname === "")
      ) {
        listsFixtureBase = candidate.origin;
      }
    } catch {
      listsFixtureBase = null;
    }
  }

  let fixturePageLimit = null;
  if (params.has("fixturePageLimit")) {
    const value = Number(params.get("fixturePageLimit"));
    if (Number.isInteger(value) && value >= 1 && value <= 50) fixturePageLimit = value;
  }

  let fixtureItemLimit = null;
  if (params.has("fixtureItemLimit")) {
    const value = Number(params.get("fixtureItemLimit"));
    if (Number.isInteger(value) && value >= 1 && value <= 10000) fixtureItemLimit = value;
  }

  return {
    fixtureBase,
    fixtureMode,
    netflixFixtureBase,
    amazonFixtureBase,
    primeFixtureBase,
    listsFixtureBase,
    fixturePageLimit,
    fixtureItemLimit,
    requestedFlow: params.get("flow") || null,
  };
}

const options = readOptions();

function buildFlows() {
  const list = [
    NETFLIX_VIEWING_HISTORY_FLOW,
    AMAZON_ORDERS_FLOW,
    AMAZON_PRIME_HISTORY_FLOW,
    AMAZON_LISTS_FLOW,
  ];
  if (options.netflixFixtureBase) {
    const fixtureSite = createNetflixSite(options.netflixFixtureBase, {
      resourceOrigin: "https://www.netflix.com",
    });
    list.push(makeNetflixViewingHistoryFlow(fixtureSite, {
      id: "netflix.viewing_history.fixture",
      batchFlow: "netflix.viewing_history",
      source: "netflix",
      label: "Netflix fixture flow (no account data)",
      buttonLabel: "Netflix fixture flow",
      description:
        "Developer-only: runs the same Netflix history and ratings logic against harmless local "
        + "fixture pages. It does not contact Netflix.",
      maxPages: DEFAULT_PAGE_LIMIT,
      useOptionPageLimit: true,
    }));
  }
  if (options.amazonFixtureBase) {
    const fixtureSite = createAmazonSite(options.amazonFixtureBase, {
      resourceOrigin: "https://www.amazon.co.uk",
    });
    list.push(makeAmazonOrdersFlow(fixtureSite, {
      id: "amazon.orders.fixture",
      batchFlow: "amazon.orders",
      source: "amazon.co.uk",
      label: "Amazon orders fixture flow (no account data)",
      buttonLabel: "Amazon orders fixture flow",
      description:
        "Developer-only: runs the same Amazon.co.uk orders logic against harmless local "
        + "fixture pages. It does not contact Amazon.",
      maxPages: DEFAULT_ORDERS_PAGE_LIMIT,
      useOptionPageLimit: true,
    }));
  }
  if (options.primeFixtureBase) {
    const fixtureSite = createPrimeVideoSite(options.primeFixtureBase, {
      resourceOrigin: "https://www.amazon.co.uk",
    });
    list.push(makeAmazonPrimeHistoryFlow(fixtureSite, {
      id: "amazon.prime_video.watch_history.fixture",
      batchFlow: "amazon.prime_video.watch_history",
      source: "amazon.co.uk",
      label: "Prime Video fixture flow (no account data)",
      buttonLabel: "Prime Video fixture flow",
      description:
        "Developer-only: runs the same Prime Video watch-history logic against harmless "
        + "local fixture pages. It does not contact Amazon or Prime Video.",
      maxItems: DEFAULT_PRIME_HISTORY_ITEM_LIMIT,
      useOptionItemLimit: true,
    }));
  }
  if (options.listsFixtureBase) {
    const fixtureSite = createAmazonListsSite(options.listsFixtureBase, {
      resourceOrigin: "https://www.amazon.co.uk",
    });
    list.push(makeAmazonListsFlow(fixtureSite, {
      id: "amazon.lists.fixture",
      batchFlow: "amazon.lists",
      source: "amazon.co.uk",
      label: "Amazon lists fixture flow (no account data)",
      buttonLabel: "Amazon lists fixture flow",
      description:
        "Developer-only: runs the same Amazon.co.uk wishlist logic against harmless local "
        + "fixture pages. It does not contact Amazon.",
      maxPages: DEFAULT_LIST_PAGE_LIMIT,
    }));
  }
  list.push(TEST_FLOW);
  return list;
}

const flows = buildFlows();
let selectedFlowId = flows[0].id;
if (options.requestedFlow && flows.some((flow) => flow.id === options.requestedFlow)) {
  selectedFlowId = options.requestedFlow;
}

const IDLE_STATE = {
  status: "idle",
  flowId: null,
  flowLabel: "",
  progress: { message: "Ready. Choose a flow and start it when you are ready.", pagesVisited: 0, records: 0 },
  pause: null,
  warnings: [],
  log: [],
  startedAt: null,
  finishedAt: null,
  result: null,
};

const STATUS_LABELS = {
  idle: "Idle",
  running: "Running",
  pausing: "Pausing...",
  paused: "Paused",
  stopping: "Stopping...",
  completed: "Complete",
  partial: "Partial",
  failed: "Failed",
  stopped: "Stopped",
};

const PAUSE_TITLES = {
  sign_in: "Sign-in needed",
  confirm_profile: "Confirm profile",
  profile_select: "Choose a profile",
  challenge: "Check needed",
  unexpected: "Unexpected page",
  page_limit: "Page limit reached",
  manual: "Paused",
};

const DELIVERY_LABELS = {
  idle: "Not sent",
  sending: "Sending...",
  accepted: "Accepted",
  failed: "Not sent",
  saved: "Saved to file",
  skipped: "Not sent",
};

let activeController = null;
let startPending = false;
let lastLogSignature = "";
let connectionRequestId = 0;
let flowInputs = [];
let pendingBatch = null;
let deliveryState = { state: "idle", message: "" };

const DEVELOPER_FLOW_IDS = new Set([
  TEST_FLOW.id,
  "netflix.viewing_history.fixture",
  "amazon.orders.fixture",
  "amazon.prime_video.watch_history.fixture",
  "amazon.lists.fixture",
]);

function isDeveloperFlow(flow) {
  return DEVELOPER_FLOW_IDS.has(flow.id);
}

function flowPermissionHost(flow) {
  const origin = Array.isArray(flow.origins) ? flow.origins[0] : "";
  if (!origin) return "the site";
  try {
    return new URL(origin.replace(/\/\*$/, "/")).hostname.replace(/^www\./, "");
  } catch {
    return "the site";
  }
}

function selectedFlow() {
  return flows.find((flow) => flow.id === selectedFlowId) || flows[0];
}

function isRunActive() {
  return Boolean(activeController && ACTIVE_STATUSES.includes(activeController.state.status));
}

function buildFlowOptions() {
  elements.flowOptions.textContent = "";
  flowInputs = [];
  const groups = [
    { title: "Account flows", items: flows.filter((flow) => !isDeveloperFlow(flow)) },
    { title: "Developer test flows", items: flows.filter((flow) => isDeveloperFlow(flow)) },
  ];
  for (const group of groups) {
    if (!group.items.length) continue;
    const heading = document.createElement("div");
    heading.className = "flow-group-title";
    heading.textContent = group.title;
    elements.flowOptions.append(heading);
    for (const flow of group.items) {
      const label = document.createElement("label");
      label.className = "flow-option";
      const input = document.createElement("input");
      input.type = "radio";
      input.name = "flow";
      input.value = flow.id;
      input.checked = flow.id === selectedFlowId;
      input.addEventListener("change", () => {
        if (!input.checked) return;
        if (isRunActive() || startPending || pendingBatch) {
          input.checked = flow.id === selectedFlowId;
          return;
        }
        selectedFlowId = flow.id;
        resetRunView();
      });
      const text = document.createElement("span");
      text.className = "flow-option-text";
      const name = document.createElement("span");
      name.className = "flow-option-name";
      name.textContent = flow.label;
      const note = document.createElement("span");
      note.className = "flow-option-note";
      note.textContent = isDeveloperFlow(flow) ? "Developer test — no account data" : "Reads selected account pages";
      text.append(name, note);
      label.append(input, text);
      elements.flowOptions.append(label);
      flowInputs.push({ input, flow });
    }
  }
}

function updateFlowDetails() {
  const flow = selectedFlow();
  elements.flowLabel.textContent = flow.label;
  elements.flowDescription.textContent = flow.description || "";
  let note;
  if (flow.id === TEST_FLOW.id) {
    note = `Developer test only; requires the fixture server started by tests/extension_smoke.py. `
      + `Fixture pages: ${options.fixtureBase}. `
      + "The test flow does not read account pages or create an import batch.";
  } else if (flow.id === "netflix.viewing_history.fixture") {
    note = `Developer-only Netflix fixture pages: ${options.netflixFixtureBase}. `
      + "No Netflix account is contacted; the resulting batch is still sent to the app for review.";
  } else if (flow.id === "amazon.orders.fixture") {
    note = `Developer-only Amazon fixture pages: ${options.amazonFixtureBase}. `
      + "No Amazon account is contacted; the resulting batch is still sent to the app for review.";
  } else if (flow.id === "amazon.prime_video.watch_history.fixture") {
    note = `Developer-only Prime Video fixture pages: ${options.primeFixtureBase}. `
      + "No Amazon account is contacted; the resulting batch is still sent to the app for review.";
  } else if (flow.id === "amazon.lists.fixture") {
    note = `Developer-only Amazon lists fixture pages: ${options.listsFixtureBase}. `
      + "No Amazon account is contacted; the resulting batch is still sent to the app for review.";
  } else if (flow.id === "amazon.orders") {
    note = "Reads amazon.co.uk orders and year filters in the signed-in account. The browser asks "
      + "once for access to amazon.co.uk. Nothing is sent to the app until the run finishes; "
      + "the batch waits for your review there.";
  } else if (flow.id === "amazon.prime_video.watch_history") {
    note = "Reads the watch history of the active Prime Video profile in the signed-in account. "
      + "The browser asks once for access to amazon.co.uk. Nothing is sent to the app until the "
      + "run finishes; the batch waits for your review there.";
  } else if (flow.id === "amazon.lists") {
    note = "Reads your standard Amazon.co.uk wishlists (Alexa Shopping Lists are skipped and "
      + "reported). The browser asks once for access to amazon.co.uk. Nothing is sent to the app "
      + "until the run finishes; the batch waits for your review there.";
  } else {
    note = "Reads the viewing history and ratings of the Netflix profile you confirm. The browser "
      + "asks once for access to netflix.com. Nothing is sent to the app until the run finishes; "
      + "the batch waits for your review there.";
  }
  elements.flowNote.textContent = note;
  elements.start.textContent = startPending ? "Starting..." : `Start ${flow.buttonLabel || flow.label}`;
  document.body.dataset.selectedFlow = selectedFlowId;
}

function resetRunView() {
  activeController = null;
  pendingBatch = null;
  deliveryState = { state: "idle", message: "" };
  lastLogSignature = "";
  updateFlowDetails();
  updateDeliveryUi();
  render(IDLE_STATE);
}

function setConnection(text, pillText, state) {
  elements.connectionStatus.textContent = text;
  elements.connectionPill.textContent = pillText;
  elements.connectionPill.dataset.state = state;
  document.body.dataset.connection = state;
}

async function checkConnection() {
  const requestId = ++connectionRequestId;
  let config;
  try {
    config = await loadBridgeConfig();
  } catch {
    config = null;
  }
  if (requestId !== connectionRequestId) return { ok: false };
  if (!config) {
    setConnection(
      "Not paired. Open the extension popup and pair this browser with the app first.",
      "Not paired",
      "unpaired",
    );
    return { ok: false, reason: "Pair this browser with the app from the extension popup before starting a run." };
  }
  try {
    const status = await getAppStatus(config);
    if (requestId !== connectionRequestId) return { ok: false };
    if (status.authenticated && status.paired) {
      setConnection(`Connected to the app at ${config.endpoint}.`, "Paired", "paired");
      return { ok: true, config, status };
    }
    setConnection(
      "The app did not confirm this pairing. Create a new pairing code in the app and pair again from the popup.",
      "Action needed",
      "revoked",
    );
    return { ok: false, reason: "The app did not confirm this pairing. Pair this browser again from the extension popup." };
  } catch (error) {
    if (requestId !== connectionRequestId) return { ok: false };
    if (error?.status === 401) {
      setConnection(
        "The app no longer accepts this pairing. Create a new pairing code in the app and pair again from the popup.",
        "Revoked",
        "revoked",
      );
      return { ok: false, reason: "The app revoked this browser's pairing. Pair again from the extension popup." };
    }
    setConnection(
      `${error?.message || "Could not reach the app."} Start the app or check the app address in the popup.`,
      "App offline",
      "offline",
    );
    return { ok: false, reason: "The app is not reachable. Open Graph Knowledge and check the pairing in the extension popup." };
  }
}

function formatLocalTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleTimeString([], { hour12: false });
}

function updateButtons(state) {
  const status = state?.status || "idle";
  const active = ACTIVE_STATUSES.includes(status);
  const blockedByBatch = Boolean(pendingBatch);
  elements.start.disabled = startPending || active || blockedByBatch;
  elements.pause.disabled = status !== "running";
  elements.resume.disabled = status !== "paused";
  elements.stop.disabled = !["running", "pausing", "paused"].includes(status);
  for (const { input } of flowInputs) {
    input.disabled = active || startPending || blockedByBatch;
  }
}

function renderLog(entries) {
  const signature = entries.map((entry) => `${entry.at}|${entry.level}|${entry.message}`).join("\n");
  if (signature === lastLogSignature) return;
  lastLogSignature = signature;
  elements.logList.textContent = "";
  for (const entry of entries) {
    const item = document.createElement("li");
    item.className = `log-entry log-${entry.level || "info"}`;
    const time = document.createElement("span");
    time.className = "log-time";
    time.textContent = formatLocalTime(entry.at);
    const text = document.createElement("span");
    text.className = "log-text";
    text.textContent = entry.message;
    item.append(time, text);
    elements.logList.append(item);
  }
  elements.logList.scrollTop = elements.logList.scrollHeight;
}

function truncatedCoverageItems(coverage) {
  const preview = { ...coverage };
  for (const key of ["resources", "interactions", "memberships"]) {
    const items = Array.isArray(coverage[key]) ? coverage[key] : [];
    preview[key] = items.length > 12
      ? [...items.slice(0, 3), `… ${items.length - 3} more not shown in this preview`]
      : items;
  }
  return preview;
}

function coverageForDisplay(coverage) {
  const preview = truncatedCoverageItems(coverage);
  if (Array.isArray(coverage.parts)) {
    preview.parts = coverage.parts.map((part) => truncatedCoverageItems(part));
  }
  return preview;
}

function renderResult(state) {
  const result = state?.result;
  if (!result) {
    elements.resultCard.hidden = true;
    delete document.body.dataset.coverageStatus;
    return;
  }
  const coverage = result.coverage || {};
  const coverageStatus = coverage.status || "failed";
  elements.resultCard.hidden = false;
  elements.resultStatus.dataset.status = coverageStatus;
  elements.resultStatus.textContent = coverageStatus.charAt(0).toUpperCase() + coverageStatus.slice(1);
  elements.resultFlow.textContent = result.flowLabel || result.flowId || "—";
  elements.resultCoverageStatus.textContent = coverageStatus;
  elements.resultStopReason.textContent = result.stopReason || "—";
  elements.resultWarnings.textContent = (result.warnings || []).length
    ? result.warnings.join(" ") : "None";
  elements.resultResources.textContent = String((coverage.resources || []).length);
  elements.resultInteractions.textContent = String((coverage.interactions || []).length);
  elements.resultStarted.textContent = result.startedAt ? new Date(result.startedAt).toLocaleString() : "—";
  elements.resultFinished.textContent = result.finishedAt ? new Date(result.finishedAt).toLocaleString() : "—";
  elements.coverageJson.textContent = JSON.stringify(coverageForDisplay(coverage), null, 2);
  document.body.dataset.coverageStatus = coverageStatus;
}

function render(state) {
  const status = state?.status || "idle";
  document.body.dataset.runState = status;
  document.body.dataset.pauseKind = state?.pause?.kind || "";
  elements.runStatus.textContent = STATUS_LABELS[status] || status;
  elements.runStatus.dataset.state = status;

  updateButtons(state);

  const paused = status === "paused" && state.pause;
  elements.pauseBanner.hidden = !paused;
  if (paused) {
    elements.pauseTitle.textContent = PAUSE_TITLES[state.pause.kind] || "Paused";
    elements.pauseMessage.textContent = state.pause.message;
  } else {
    elements.pauseTitle.textContent = "Paused";
    elements.pauseMessage.textContent = "";
  }
  const pageLimitPause = Boolean(paused && state.pause.kind === "page_limit");
  elements.resumeAll.hidden = !pageLimitPause;
  elements.resumeAll.disabled = !pageLimitPause;
  elements.resume.textContent = pageLimitPause ? `Get ${PAGE_LIMIT_STEP} more pages` : "Resume";
  const canExportOnStop = Boolean(selectedFlow().batchFlow)
    && Number(state?.progress?.records || 0) > 0;
  elements.stop.textContent = pageLimitPause
    ? "Finish & export current selection"
    : (canExportOnStop ? "Stop & export" : "Stop");

  const progress = state?.progress || { message: "Ready.", pagesVisited: 0, records: 0 };
  elements.progressMessage.textContent = progress.message || "Ready.";
  elements.pagesVisited.textContent = String(progress.pagesVisited || 0);
  elements.recordsRead.textContent = String(progress.records || 0);
  elements.progressPages.textContent = `${progress.pagesVisited || 0} page${progress.pagesVisited === 1 ? "" : "s"}`;

  renderLog(state?.log || []);
  renderResult(state);
}

function updateDeliveryUi() {
  document.body.dataset.deliveryState = deliveryState.state;
  const show = deliveryState.state !== "idle";
  elements.deliveryCard.hidden = !show;
  elements.deliveryPill.textContent = DELIVERY_LABELS[deliveryState.state] || deliveryState.state;
  elements.deliveryPill.dataset.state = deliveryState.state;
  elements.deliveryMessage.textContent = deliveryState.message || "";
  const failed = deliveryState.state === "failed" && Boolean(pendingBatch);
  elements.retryDelivery.hidden = !failed;
  elements.saveBatch.hidden = !failed;
  elements.retryDelivery.disabled = !failed || deliveryState.state === "sending";
}

function setDelivery(state, message) {
  deliveryState = { state, message: message || "" };
  updateDeliveryUi();
  updateButtons(activeController?.state || IDLE_STATE);
}

function downloadBatchFile(batch) {
  const blob = new Blob([JSON.stringify(batch, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `graph-knowledge-batch-${batch.batchId}.json`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

async function updateStoredSummaryDelivery() {
  try {
    const summary = await loadLastRunSummary();
    if (!summary || !summary.batchFlow) return;
    summary.deliveryState = deliveryState.state;
    summary.deliveryMessage = deliveryState.message;
    if (deliveryState.state === "accepted" || deliveryState.state === "saved") {
      summary.hasBatch = true;
    }
    await saveLastRunSummary(summary);
  } catch {
    // Keeping the popup summary current is best effort.
  }
}

async function saveSummary(result, batchId = null, hasBatch = false) {
  if (!result) return;
  try {
    await saveLastRunSummary({
      flowId: result.flowId,
      flowLabel: result.flowLabel,
      batchFlow: result.batchFlow || null,
      batchId: hasBatch ? batchId : null,
      hasBatch: Boolean(hasBatch && batchId),
      runStatus: result.runStatus,
      coverageStatus: result.coverage?.status || "failed",
      stopReason: result.stopReason,
      finishedAt: result.finishedAt,
      pagesVisited: result.pagesVisited,
      resourceCount: Array.isArray(result.coverage?.resources) ? result.coverage.resources.length : 0,
      interactionCount: Array.isArray(result.coverage?.interactions) ? result.coverage.interactions.length : 0,
      deliveryState: deliveryState.state,
      deliveryMessage: deliveryState.message,
    });
  } catch {
    // A summary-storage failure must not change the run or delivery result.
  }
}

async function deliverPendingBatch() {
  if (!pendingBatch) return;
  const batch = pendingBatch;
  setDelivery("sending", "Sending the validated batch to the local app...");
  let config = null;
  try {
    config = await loadBridgeConfig();
  } catch {
    config = null;
  }
  if (!config) {
    setDelivery(
      "failed",
      "This browser is not paired with the app. Pair from the extension popup, then retry or save the batch file.",
    );
    return;
  }
  try {
    const response = await deliverBatch(config, batch);
    pendingBatch = null;
    try {
      await clearUnsentBatch();
    } catch {
      // The batch was sent; a leftover draft is harmless and cannot start a run.
    }
    setDelivery(
      "accepted",
      response.duplicate
        ? "The app already had this batch, so it was not queued again. Open the Data tab and click Review."
        : "Batch accepted by the app. Open the Data tab and click Review to import it.",
    );
    await updateStoredSummaryDelivery();
  } catch (error) {
    try {
      await saveUnsentBatch(batch);
    } catch {
      // The batch is still in this runner tab for Retry/Save.
    }
    setDelivery(
      "failed",
      `${error?.message || "Could not send the batch."} Retry, or save the batch file and use Settings → Import batch file in the app.`,
    );
  }
}

async function savePendingBatch() {
  if (!pendingBatch) return;
  const batch = pendingBatch;
  downloadBatchFile(batch);
  pendingBatch = null;
  try {
    await clearUnsentBatch();
  } catch {
    // The file download was initiated; storage cleanup is best effort.
  }
  setDelivery(
    "saved",
    `Saved to your browser's Downloads folder as graph-knowledge-batch-${batch.batchId}.json. `
    + "Import it in the app with Settings → Import batch file... and then start another run.",
  );
  await updateStoredSummaryDelivery();
}

async function startRun() {
  if (startPending) return;
  if (pendingBatch) {
    elements.progressMessage.textContent =
      "Send or save the previous batch file before starting another run.";
    return;
  }
  const flow = selectedFlow();
  let permissionPromise = null;
  if (Array.isArray(flow.origins) && flow.origins.length) {
    // Invoke the permission prompt synchronously inside the click gesture.
    try {
      permissionPromise = api.permissions.request({ origins: flow.origins });
    } catch (error) {
      permissionPromise = Promise.resolve(false);
    }
  }

  startPending = true;
  render(activeController?.state || IDLE_STATE);

  const connection = await checkConnection();
  if (!connection.ok) {
    startPending = false;
    render(activeController?.state || IDLE_STATE);
    elements.progressMessage.textContent = connection.reason || "Pair with the app before starting.";
    return;
  }
  if (permissionPromise) {
    let granted = false;
    try {
      granted = await permissionPromise;
    } catch {
      granted = false;
    }
    if (!granted) {
      startPending = false;
      render(activeController?.state || IDLE_STATE);
      elements.progressMessage.textContent =
        `Access to ${flowPermissionHost(flow)} was not granted. Start the flow again and allow access to continue.`;
      return;
    }
  }

  pendingBatch = null;
  deliveryState = { state: "idle", message: "" };
  updateDeliveryUi();
  lastLogSignature = "";

  const controller = new RunController({ api, onChange: render });
  activeController = controller;
  await controller.start(flow, { ...options });
  startPending = false;
  const result = controller.state.result;
  render(controller.state);

  let resultBatchId = null;
  if (result && result.batchFlow) {
    const batch = buildBatchFromResult(result);
    if (batch) {
      pendingBatch = batch;
      resultBatchId = batch.batchId;
      updateButtons(controller.state);
      try {
        await saveUnsentBatch(batch);
      } catch {
        // Keep the batch in this tab even if persistent draft storage is unavailable.
      }
      await deliverPendingBatch();
    } else {
      const stateLabel = result.runStatus || "unknown";
      const detail = result.stopReason ? `${stateLabel}: ${result.stopReason}` : stateLabel;
      setDelivery(
        "skipped",
        `No batch was sent because the run did not complete (${detail}). See the run log for details.`,
      );
    }
  } else {
    deliveryState = { state: "idle", message: "" };
    updateDeliveryUi();
  }
  await saveSummary(result, resultBatchId, Boolean(resultBatchId));
  render(controller.state);
  updateDeliveryUi();
  checkConnection();
}

elements.start.addEventListener("click", () => {
  startRun();
});
elements.pause.addEventListener("click", () => {
  activeController?.requestPause();
});
elements.resume.addEventListener("click", () => {
  activeController?.resume("resume");
});
elements.resumeAll.addEventListener("click", () => {
  activeController?.resume("all");
});
elements.stop.addEventListener("click", () => {
  const controller = activeController;
  if (!controller) return;
  if (controller.state.status === "paused" && controller.state.pause?.kind === "page_limit") {
    // Finish gracefully: the flow can still enrich genres for what it collected
    // before returning the partial result.
    controller.resume("finish");
  } else {
    controller.stop();
  }
});
elements.retryDelivery.addEventListener("click", () => {
  deliverPendingBatch();
});
elements.saveBatch.addEventListener("click", () => {
  savePendingBatch();
});

async function initRunner() {
  buildFlowOptions();
  updateFlowDetails();
  document.body.dataset.fixtureMode = options.fixtureMode;
  try {
    const draft = await loadUnsentBatch();
    if (draft && draft.batch && typeof draft.batch.batchId === "string") {
      pendingBatch = draft.batch;
      const flowName = draft.batch.flows?.[0]?.flow || "previous run";
      deliveryState = {
        state: "failed",
        message: `An unsent batch from ${flowName} was kept from the last run (${pendingBatch.batchId}). `
          + "Retry send, or save it to your browser's Downloads folder.",
      };
    }
  } catch {
    pendingBatch = null;
  }
  updateDeliveryUi();
  render(IDLE_STATE);
  checkConnection();
}

initRunner();
window.addEventListener("focus", () => {
  if (!isRunActive()) checkConnection();
});
