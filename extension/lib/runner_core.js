// Visible-tab flow runner primitives.
//
// A flow gets a RunContext and drives one working tab through allowlisted URLs.
// The controller owns lifecycle (running, pausing, paused, stopping, terminal),
// pause/resume/stop coordination, tab cleanup and the coverage result. It contains
// no site-specific selectors and never reads cookies, passwords or network traffic.

export class RunStopped extends Error {
  constructor(message = "Stopped by user.") {
    super(message);
    this.name = "RunStopped";
  }
}

export class WorkingTabClosed extends Error {
  constructor(message = "The working tab was closed.") {
    super(message);
    this.name = "WorkingTabClosed";
  }
}

export class PageTimeout extends Error {
  constructor(message) {
    super(message);
    this.name = "PageTimeout";
  }
}

const TERMINAL_STATUSES = new Set(["completed", "partial", "stopped", "failed"]);

function nowIso() {
  return new Date().toISOString();
}

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

export function safeUrlLabel(url) {
  try {
    const parsed = new URL(url);
    return parsed.origin + parsed.pathname;
  } catch {
    return "(unreadable address)";
  }
}

export class RunController {
  constructor({ api, onChange = () => {}, pollMs = 150, navigationTimeoutMs = 30000 } = {}) {
    if (!api) throw new Error("RunController requires the extension API.");
    this.api = api;
    this.onChange = onChange;
    this.pollMs = pollMs;
    this.navigationTimeoutMs = navigationTimeoutMs;
    this.state = {
      status: "idle",
      flowId: null,
      flowLabel: "",
      progress: { message: "Ready.", pagesVisited: 0, records: 0 },
      pause: null,
      warnings: [],
      log: [],
      startedAt: null,
      finishedAt: null,
      result: null,
    };
    this._flow = null;
    this._options = {};
    this._context = null;
    this._stopRequested = false;
    this._manualPauseRequested = false;
    this._pauseWake = null;
    this._tabId = null;
    this._tabRemoved = false;
    this._tabRemovedListener = null;
    this._partialReason = null;
    this._partialOutputProvider = null;
  }

  _emit() {
    try {
      this.onChange(this.state);
    } catch (error) {
      // A display callback must never break a collection run.
      console.error("Runner display callback failed:", error);
    }
  }

  _pushLog(message, level = "info") {
    this.state.log.push({ at: nowIso(), level, message: String(message) });
    if (this.state.log.length > 300) this.state.log.shift();
  }

  _log(message, level = "info") {
    this._pushLog(message, level);
    this._emit();
  }

  async start(flow, options = {}) {
    if (this.state.status !== "idle") {
      throw new Error("A run has already been started on this controller.");
    }
    if (!flow || typeof flow.run !== "function" || typeof flow.isAllowedUrl !== "function") {
      throw new Error("The flow definition is incomplete.");
    }
    this._flow = flow;
    this._options = { ...options };
    this._stopRequested = false;
    this._manualPauseRequested = false;
    this._pauseWake = null;
    this._tabId = null;
    this._tabRemoved = false;
    this._partialReason = null;
    this._partialOutputProvider = null;
    this.state = {
      status: "running",
      flowId: flow.id,
      flowLabel: flow.label || flow.id,
      progress: { message: "Starting...", pagesVisited: 0, records: 0 },
      pause: null,
      warnings: [],
      log: [],
      startedAt: nowIso(),
      finishedAt: null,
      result: null,
    };
    this._context = new RunContext(this);
    this._log(`Started: ${this.state.flowLabel}`);

    try {
      const output = await flow.run(this._context, this._options);
      if (this._stopRequested) {
        if (!output) throw new RunStopped();
        this._finish(
          "partial",
          this._partialReason || "Stopped by user. Everything collected up to that point was kept.",
          output,
        );
      } else if (this._partialReason) {
        this._finish("partial", this._partialReason, output);
      } else {
        this._finish("completed", null, output);
      }
    } catch (error) {
      if (this._stopRequested || error instanceof RunStopped) {
        let salvaged = null;
        if (this._partialOutputProvider) {
          try {
            salvaged = this._partialOutputProvider();
          } catch {
            salvaged = null;
          }
        }
        if (salvaged) {
          this._finish(
            "partial",
            this._partialReason || "Stopped by user. Everything collected up to that point was kept.",
            salvaged,
          );
        } else {
          this._finish("stopped", "Stopped by user.");
        }
      } else if (this._tabRemoved || error instanceof WorkingTabClosed) {
        this._finish("failed", "The working tab was closed.");
      } else {
        this._finish("failed", error?.message ? String(error.message) : String(error));
      }
    } finally {
      await this._cleanupWorkingTab();
    }
    return this.state.result;
  }

  requestPause() {
    if (this.state.status !== "running") return;
    this._manualPauseRequested = true;
    this.state.status = "pausing";
    this._log("Pause requested; waiting for a safe checkpoint.");
  }

  resume(action = "resume") {
    if (this.state.status !== "paused" || !this._pauseWake) return;
    const wake = this._pauseWake;
    this._pauseWake = null;
    this.state.status = "running";
    this.state.pause = null;
    let resumeMessage = "Resumed.";
    if (action === "all") resumeMessage = "Resumed; reading all remaining pages.";
    if (action === "finish") resumeMessage = "Finishing at the page limit; exporting the current selection.";
    this._pushLog(resumeMessage);
    this._emit();
    wake.resolve(action);
  }

  stop() {
    if (!["running", "pausing", "paused"].includes(this.state.status)) return;
    this._stopRequested = true;
    this._manualPauseRequested = false;
    this.state.status = "stopping";
    this._pushLog("Stop requested.", "warning");
    this._emit();
    const wake = this._pauseWake;
    if (wake) {
      this._pauseWake = null;
      wake.reject(new RunStopped());
    }
  }

  async _pause(kind, message) {
    if (this._stopRequested) throw new RunStopped();
    if (this._tabRemoved) throw new WorkingTabClosed();
    this._manualPauseRequested = false;
    this.state.status = "paused";
    this.state.pause = { kind, message };
    this._pushLog(`Paused (${kind}): ${message}`, "warning");
    this._emit();
    return new Promise((resolve, reject) => {
      this._pauseWake = { resolve, reject };
    });
  }

  _finish(status, stopReason, flowOutput = null) {
    if (TERMINAL_STATUSES.has(this.state.status)) return;
    const finishedAt = nowIso();
    const coverageStatus = status === "completed" ? "complete"
      : status === "partial" ? "partial"
        : status === "stopped" ? "partial" : "failed";
    const reason = status === "completed" ? null : (stopReason || "The run did not complete.");
    const data = flowOutput && typeof flowOutput === "object" ? flowOutput : {};
    const batchFlow = this._flow.batchFlow || null;

    // A flow may return one coverage shape, or several flows in `parts` when
    // one run collects related areas (for example Netflix history and ratings).
    // Each part becomes its own contract flow in the batch; the aggregate
    // coverage keeps a unique resource list and all interactions for display.
    let parts = null;
    if (Array.isArray(data.parts) && data.parts.length) {
      parts = data.parts
        .filter((part) => part && typeof part === "object")
        .map((part) => {
          const partStatus = ["complete", "partial", "skipped", "failed"].includes(part.status)
            ? part.status : "failed";
          const dateRange = part.dateRange
            && typeof part.dateRange.first === "string"
            && typeof part.dateRange.last === "string"
            ? { first: part.dateRange.first, last: part.dateRange.last } : null;
          return {
            flow: typeof part.flow === "string" && part.flow
              ? part.flow : (batchFlow || this._flow.id),
            status: partStatus,
            stopReason: typeof part.stopReason === "string" ? part.stopReason : null,
            warnings: Array.isArray(part.warnings) ? part.warnings.map(String) : [],
            dateRange,
            resources: Array.isArray(part.resources) ? part.resources : [],
            interactions: Array.isArray(part.interactions) ? part.interactions : [],
            memberships: Array.isArray(part.memberships) ? part.memberships : [],
          };
        });
      if (!parts.length) parts = null;
    }

    let coverage;
    if (parts) {
      const resourcesByKey = new Map();
      const unkeyed = [];
      const interactions = [];
      const memberships = [];
      const firstDates = [];
      const lastDates = [];
      for (const part of parts) {
        for (const resource of part.resources) {
          const key = resource && typeof resource.key === "string" ? resource.key : null;
          if (key) {
            if (!resourcesByKey.has(key)) resourcesByKey.set(key, resource);
          } else if (resource && typeof resource === "object") {
            unkeyed.push(resource);
          }
        }
        interactions.push(...part.interactions);
        memberships.push(...part.memberships);
        if (part.dateRange) {
          firstDates.push(part.dateRange.first);
          lastDates.push(part.dateRange.last);
        }
      }
      const resources = [...resourcesByKey.values(), ...unkeyed];
      firstDates.sort();
      lastDates.sort();
      const dateRange = firstDates.length
        ? { first: firstDates[0], last: lastDates[lastDates.length - 1] }
        : (data.dateRange || null);
      coverage = {
        flow: batchFlow || this._flow.id,
        status: coverageStatus,
        stopReason: reason,
        warnings: [...this.state.warnings],
        dateRange,
        resources,
        interactions,
        memberships,
        parts,
      };
    } else {
      coverage = {
        flow: batchFlow || this._flow.id,
        status: coverageStatus,
        stopReason: reason,
        warnings: [...this.state.warnings],
        dateRange: data.dateRange || null,
        resources: Array.isArray(data.resources) ? data.resources : [],
        interactions: Array.isArray(data.interactions) ? data.interactions : [],
        memberships: Array.isArray(data.memberships) ? data.memberships : [],
      };
    }
    const result = {
      runStatus: status,
      flowId: this._flow.id,
      batchFlow,
      flowLabel: this._flow.label || this._flow.id,
      source: this._flow.source || null,
      context: data.context && typeof data.context === "object" ? data.context : {},
      startedAt: this.state.startedAt,
      finishedAt,
      stopReason: reason,
      warnings: [...this.state.warnings],
      pagesVisited: this.state.progress.pagesVisited,
      recordsRead: this.state.progress.records,
      coverage,
    };
    this._pauseWake = null;
    this._manualPauseRequested = false;
    this.state.status = status;
    this.state.pause = null;
    this.state.finishedAt = finishedAt;
    this.state.result = result;
    if (status === "completed") {
      this.state.progress.message = "Completed.";
      this._pushLog("Completed.", "success");
    } else if (status === "partial") {
      this.state.progress.message = "Completed with partial coverage.";
      this._pushLog(`Completed with partial coverage: ${reason}`, "warning");
    } else if (status === "stopped") {
      this.state.progress.message = "Stopped.";
      this._pushLog("Stopped before completion.", "warning");
    } else {
      this.state.progress.message = "Failed.";
      this._pushLog(`Failed: ${reason}`, "error");
    }
    this._emit();
  }

  _registerWorkingTab(tabId) {
    this._unregisterWorkingTab();
    this._tabRemovedListener = (removedId) => {
      if (removedId !== this._tabId) return;
      this._tabRemoved = true;
      const wake = this._pauseWake;
      if (wake) {
        this._pauseWake = null;
        wake.reject(new WorkingTabClosed());
      }
    };
    this.api.tabs.onRemoved.addListener(this._tabRemovedListener);
  }

  _unregisterWorkingTab() {
    if (this._tabRemovedListener) {
      try {
        this.api.tabs.onRemoved.removeListener(this._tabRemovedListener);
      } catch {
        // Listener removal can fail only during extension shutdown.
      }
      this._tabRemovedListener = null;
    }
  }

  async _cleanupWorkingTab() {
    this._unregisterWorkingTab();
    const tabId = this._tabId;
    this._tabId = null;
    if (tabId !== null) {
      try {
        await this.api.tabs.remove(tabId);
      } catch {
        // Already closed by the user or the browser.
      }
    }
  }

  _assertAllowedUrl(url) {
    let allowed = false;
    try {
      allowed = Boolean(this._flow.isAllowedUrl(url, this._options));
    } catch {
      allowed = false;
    }
    if (!allowed) {
      throw new Error(`Blocked navigation outside this flow: ${safeUrlLabel(url)}.`);
    }
  }

  _startNavigationWait(tabId, targetUrl = "", previousUrl = "") {
    let cancel = () => {};
    const promise = new Promise((resolve, reject) => {
      let settled = false;
      let timer = null;
      let poll = null;
      let navigationStarted = false;
      const cleanup = () => {
        if (settled) return false;
        settled = true;
        clearTimeout(timer);
        clearInterval(poll);
        this.api.tabs.onUpdated.removeListener(onUpdated);
        this.api.tabs.onRemoved.removeListener(onRemoved);
        return true;
      };
      const finish = (callback, value) => {
        if (cleanup()) callback(value);
      };
      const onUpdated = (id, changeInfo, tab) => {
        if (id !== tabId) return;
        const currentUrl = (tab && typeof tab.url === "string" && tab.url)
          || (typeof changeInfo.url === "string" && changeInfo.url)
          || "";
        // Firefox can report the initial about:blank tab as complete after the
        // waiter is attached and before tabs.update starts the target navigation.
        // Ignore that stale completion instead of resolving on the old page.
        const samePageReload = Boolean(targetUrl) && targetUrl === previousUrl;
        if (samePageReload) navigationStarted = true;
        if (targetUrl && currentUrl && currentUrl !== previousUrl) navigationStarted = true;
        if (changeInfo.url && changeInfo.url !== previousUrl) navigationStarted = true;
        if (!targetUrl || navigationStarted) {
          if (changeInfo.status === "complete") finish(resolve, true);
        }
      };
      const onRemoved = (id) => {
        if (id === tabId) finish(reject, new WorkingTabClosed());
      };
      timer = setTimeout(
        () => finish(reject, new PageTimeout("Timed out waiting for the page to load.")),
        this.navigationTimeoutMs,
      );
      poll = setInterval(() => {
        if (this._stopRequested) finish(reject, new RunStopped());
        else if (this._tabRemoved) finish(reject, new WorkingTabClosed());
      }, this.pollMs);
      this.api.tabs.onUpdated.addListener(onUpdated);
      this.api.tabs.onRemoved.addListener(onRemoved);
      cancel = () => {
        cleanup();
      };
    });
    return { promise, cancel: () => cancel() };
  }

  async _navigateInternal(url) {
    this._assertAllowedUrl(url);
    const tabId = this._context._requireTabId();
    await this._context.checkpoint();
    this._log(`Opening ${safeUrlLabel(url)}.`);
    let previousUrl = "";
    try {
      const tab = await this.api.tabs.get(tabId);
      previousUrl = typeof tab?.url === "string" ? tab.url : "";
    } catch {
      previousUrl = "";
    }
    const waiter = this._startNavigationWait(tabId, url, previousUrl);
    try {
      await this.api.tabs.update(tabId, { url });
    } catch (error) {
      waiter.cancel();
      throw error;
    }
    await waiter.promise;
  }

  async _evaluate(tabId, func, args) {
    if (this._tabRemoved) throw new WorkingTabClosed();
    try {
      const results = await this.api.scripting.executeScript({
        target: { tabId },
        func,
        args,
      });
      if (!Array.isArray(results) || !results.length) {
        throw new Error("The page script returned no result.");
      }
      return results[0].result;
    } catch (error) {
      if (this._tabRemoved || /No tab with id/i.test(String(error?.message || error))) {
        throw new WorkingTabClosed();
      }
      throw error;
    }
  }
}

export class RunContext {
  constructor(controller) {
    this._c = controller;
  }

  _requireTabId() {
    if (this._c._tabId === null) {
      throw new Error("Open a working tab before reading the page.");
    }
    if (this._c._tabRemoved) throw new WorkingTabClosed();
    return this._c._tabId;
  }

  async checkpoint() {
    if (this._c._stopRequested) throw new RunStopped();
    if (this._c._tabRemoved) throw new WorkingTabClosed();
    if (this._c._manualPauseRequested) {
      this._c._manualPauseRequested = false;
      await this._c._pause("manual", "Paused by you. Click Resume to continue.");
    }
    if (this._c._stopRequested) throw new RunStopped();
    if (this._c._tabRemoved) throw new WorkingTabClosed();
  }

  async pause(kind, message) {
    return this._c._pause(String(kind || "pause"), String(message || "Paused."));
  }

  markPartial(reason) {
    const text = String(reason || "").trim();
    if (!text) throw new Error("A partial-coverage reason is required.");
    this._c._partialReason = text;
    if (!this._c.state.warnings.includes(text)) this._c.state.warnings.push(text);
    this._c._pushLog(`Coverage will be partial: ${text}`, "warning");
    this._c._emit();
  }

  setPartialOutputProvider(provider) {
    // A flow can register a cheap, non-throwing builder for everything it has
    // collected so far. If the run is stopped or unwinds unexpectedly, the
    // controller salvages that output as a partial result instead of losing it.
    this._c._partialOutputProvider = typeof provider === "function" ? provider : null;
  }

  progress(message, metrics = {}) {
    if (typeof message === "string" && message) this._c.state.progress.message = message;
    if (Number.isFinite(metrics.pagesVisited)) this._c.state.progress.pagesVisited = metrics.pagesVisited;
    if (Number.isFinite(metrics.records)) this._c.state.progress.records = metrics.records;
    this._c._emit();
  }

  log(message, level = "info") {
    this._c._log(message, level);
  }

  warn(message) {
    const text = String(message);
    this._c.state.warnings.push(text);
    this._c._log(text, "warning");
  }

  async openWorkingTab(url) {
    await this.checkpoint();
    if (this._c._tabId !== null) throw new Error("A working tab is already open for this run.");
    this._c._assertAllowedUrl(url);
    const tab = await this._c.api.tabs.create({ url: "about:blank", active: true });
    if (!tab || tab.id === undefined) throw new Error("The browser did not create a working tab.");
    this._c._tabId = tab.id;
    this._c._tabRemoved = false;
    this._c._registerWorkingTab(tab.id);
    this._c._log(`Opened a working tab for ${safeUrlLabel(url)}.`);
    await this._c._navigateInternal(url);
  }

  async navigate(url) {
    await this._c._navigateInternal(url);
  }

  async followLink(selector) {
    await this.checkpoint();
    const tabId = this._requireTabId();
    const href = await this._c._evaluate(
      tabId,
      (linkSelector) => {
        const candidate = document.querySelector(linkSelector);
        if (!candidate) return null;
        const anchor = candidate instanceof HTMLAnchorElement
          ? candidate : candidate.closest("a[href]");
        return anchor ? anchor.href : null;
      },
      [selector],
    );
    if (!href) throw new Error(`Expected link was not found: ${selector}`);
    await this._c._navigateInternal(href);
  }

  async evaluate(func, args = []) {
    const tabId = this._requireTabId();
    return this._c._evaluate(tabId, func, args);
  }

  async currentUrl() {
    const tabId = this._requireTabId();
    try {
      const tab = await this._c.api.tabs.get(tabId);
      return tab.url || "";
    } catch (error) {
      if (this._c._tabRemoved || /No tab with id/i.test(String(error?.message || error))) {
        throw new WorkingTabClosed();
      }
      throw error;
    }
  }

  async guardCurrentUrl() {
    while (true) {
      await this.checkpoint();
      const url = await this.currentUrl();
      if (this._c._flow.isAllowedUrl(url, this._c._options)) return url;
      const label = safeUrlLabel(url);
      await this._c._pause(
        "unexpected",
        `The working tab is on a page this flow cannot read (${label}). Return it to a supported page, then click Resume.`,
      );
    }
  }

  async waitFor(predicate, args = [], { timeoutMs = 15000, intervalMs = 200, description = "the page condition" } = {}) {
    const deadline = Date.now() + timeoutMs;
    while (true) {
      await this.checkpoint();
      try {
        const value = await this.evaluate(predicate, args);
        if (value) return value;
      } catch (error) {
        if (error instanceof WorkingTabClosed || this._c._tabRemoved) throw new WorkingTabClosed();
      }
      if (Date.now() >= deadline) {
        throw new PageTimeout(`Timed out waiting for ${description}.`);
      }
      await delay(Math.min(intervalMs, Math.max(0, deadline - Date.now())));
    }
  }

  async waitForSelector(selector, options = {}) {
    const { timeoutMs = 15000, intervalMs = 200, visible = false } = options;
    return this.waitFor(
      (targetSelector, requireVisible) => {
        const element = document.querySelector(targetSelector);
        if (!element) return false;
        if (!requireVisible) return true;
        const style = getComputedStyle(element);
        const rect = element.getBoundingClientRect();
        return !element.hidden && style.display !== "none" && style.visibility !== "hidden"
          && rect.width > 0 && rect.height > 0;
      },
      [selector, Boolean(visible)],
      {
        timeoutMs,
        intervalMs,
        description: `the page element ${selector}`,
      },
    );
  }

  async sleep(milliseconds) {
    const end = Date.now() + milliseconds;
    while (Date.now() < end) {
      await this.checkpoint();
      await delay(Math.min(200, Math.max(0, end - Date.now())));
    }
    await this.checkpoint();
  }
}
