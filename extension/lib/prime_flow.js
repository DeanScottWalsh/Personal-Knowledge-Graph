// Amazon.co.uk Prime Video watch-history flow.
//
// Reads the visible Prime Video watch-history page for the active Prime Video
// profile, follows its infinite-scroll trigger and aggregates movie/series
// entries. The same logic runs against harmless local fixture pages.

import { parseAmazonOrderDate } from "./amazon_flow.js";

export const DEFAULT_PRIME_HISTORY_ITEM_LIMIT = 1000;
const STAGNANT_SCROLL_ROUNDS = 2;
const SCROLL_WAIT_MS = 5000;

const SIGN_IN_MESSAGE =
  "Amazon is asking you to sign in. Sign in in the working tab, then click Resume.";
const CHALLENGE_MESSAGE =
  "Amazon asked for a check in the working tab. Complete the check in that tab, then click Resume.";
const UNEXPECTED_HISTORY_MESSAGE =
  "The working tab did not show the Prime Video watch history page. Check the tab, then click Resume.";

function primePathAllowed(pathname) {
  const path = String(pathname || "").toLowerCase();
  if (path === "/gp/video/settings/watch-history" || path.startsWith("/gp/video/settings/watch-history/")) {
    return true;
  }
  if (path === "/gp/video/storefront" || path.startsWith("/gp/video/storefront/")) return true;
  if (path === "/gp/video/profiles" || path.startsWith("/gp/video/profiles/")) return true;
  if (path.startsWith("/ap/")) return true;
  if (path.startsWith("/gp/sign-in") || path.startsWith("/gp/register")) return true;
  if (path.startsWith("/errors/validatecaptcha")) return true;
  return false;
}

export function createPrimeVideoSite(origin, { resourceOrigin = origin } = {}) {
  const base = String(origin || "").replace(/\/+$/, "");
  const resourceBase = String(resourceOrigin || origin).replace(/\/+$/, "");
  const parsed = new URL(base);
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("The Prime Video site origin must use http or https.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("The Prime Video site origin must not contain credentials.");
  }
  return {
    origin: parsed.origin,
    historyUrl: `${parsed.origin}/gp/video/settings/watch-history`,
    videoUrl(gti) {
      return `${resourceBase}/gp/video/detail/${encodeURIComponent(gti)}`;
    },
    isAllowedUrl(url) {
      try {
        const candidate = new URL(url);
        if (candidate.username || candidate.password) return false;
        return candidate.origin === parsed.origin && primePathAllowed(candidate.pathname);
      } catch {
        return false;
      }
    },
  };
}

// ---------------------------------------------------------------------------
// Self-contained page functions (serialized into the working tab)

function pageDetectPrimeHistoryState() {
  const path = location.pathname.toLowerCase();
  const captcha = document.querySelector(
    '#captchacharacters, form[action*="validateCaptcha" i], input[name*="captcha" i]',
  );
  if (path.includes("validatecaptcha") || captcha) return { kind: "challenge" };
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], #ap_password, #signInSubmit',
  );
  if (
    path.startsWith("/ap/") || path.includes("/signin") || path.includes("/sign-in")
    || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  const root = document.querySelector('[data-testid="activity-history-items"]');
  const pathIsHistory = path === "/gp/video/settings/watch-history"
    || path.startsWith("/gp/video/settings/watch-history/");
  const title = (document.title || "").toLowerCase();
  if (root || (pathIsHistory && (document.readyState === "complete" || /prime video/i.test(title)))) {
    return { kind: "history" };
  }
  if (document.readyState === "complete") return { kind: "other" };
  return null;
}

function pageReadPrimeProfile() {
  const candidates = Array.from(document.querySelectorAll('[data-testid^="active-profile-"]'));
  if (!candidates.length) return "";
  const visible = candidates.find((element) => {
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  });
  const marker = visible || candidates[0];
  const testid = marker.getAttribute("data-testid") || "";
  let name = testid.startsWith("active-profile-") ? testid.slice("active-profile-".length) : "";
  try {
    name = decodeURIComponent(name);
  } catch {
    // Keep the raw suffix if it is not valid percent-encoding.
  }
  return name.replace(/\s+/g, " ").trim();
}

function pagePrimeHistoryRootPresent() {
  return Boolean(document.querySelector('[data-testid="activity-history-items"]'));
}

function pageExtractPrimeHistory() {
  const root = document.querySelector('[data-testid="activity-history-items"]');
  if (!root) return { present: false, items: [], triggerPresent: false, totalRows: 0 };
  const records = [];
  const seenRows = new Set();
  const groups = Array.from(root.querySelectorAll('[data-testid^="wh-date-"]'));
  for (const group of groups) {
    let dateText = (group.getAttribute("data-testid") || "").slice("wh-date-".length).trim();
    if (!dateText) dateText = (group.textContent || "").replace(/\s+/g, " ").trim();
    const groupLi = group.closest("li") || group.parentElement;
    if (!groupLi) continue;
    const rows = Array.from(groupLi.querySelectorAll('[data-testid="activity-history-item"]'));
    for (const row of rows) {
      if (seenRows.has(row)) continue;
      seenRows.add(row);
      const links = Array.from(row.querySelectorAll('a[href*="/gp/video/detail/"]'));
      let title = "";
      let href = "";
      for (const link of links) {
        if (!href) href = link.getAttribute("href") || "";
        const candidates = [
          (link.textContent || "").replace(/\s+/g, " ").trim(),
          (link.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim(),
          (link.querySelector("img")?.alt || "").replace(/\s+/g, " ").trim(),
        ];
        for (const candidate of candidates) {
          if (candidate && candidate.length > title.length) title = candidate;
        }
      }
      if (!title) {
        title = (row.querySelector("img")?.alt || "").replace(/\s+/g, " ").trim();
      }
      const match = String(href).match(/\/gp\/video\/detail\/([A-Za-z0-9_-]+)/);
      const badge = row.querySelector('[data-testid^="wh-episodes-watched-"]');
      const badgeText = (badge?.innerText || badge?.textContent || "").replace(/\s+/g, " ").trim();
      const numberMatch = badgeText.match(/(\d{1,4})\s*(?:episodes?|ep\.?)\s*watched/i)
        || badgeText.match(/(\d{1,4})\s+episodes?/i);
      const controlText = Array.from(row.querySelectorAll("button")).map(
        (button) => `${button.getAttribute("aria-label") || ""} ${button.textContent || ""}`,
      ).join(" ");
      const isSeries = Boolean(badge)
        || /\bseason\s+\d+\b/i.test(title)
        || /\bepisodes?\b/i.test(controlText);
      let expandedEpisodeCount = 0;
      const sibling = row.nextElementSibling;
      if (sibling) {
        expandedEpisodeCount = sibling.querySelectorAll(
          '[data-testid="activity-history-item-episode"]',
        ).length;
      }
      records.push({
        titleId: match ? match[1] : null,
        title,
        dateText,
        isSeries,
        badgeCount: numberMatch ? Number(numberMatch[1]) : null,
        expandedEpisodeCount,
      });
    }
  }
  const trigger = document.querySelector('[data-testid="infinite-scroll-trigger"]');
  let triggerPresent = false;
  if (trigger) {
    const style = getComputedStyle(trigger);
    triggerPresent = style.display !== "none" && style.visibility !== "hidden";
  }
  return {
    present: true,
    items: records,
    triggerPresent,
    totalRows: records.length,
  };
}

function pageExpandPrimeSeries(titleIds) {
  const wanted = new Set(Array.isArray(titleIds) ? titleIds : []);
  if (!wanted.size) return 0;
  let clicked = 0;
  const rows = Array.from(document.querySelectorAll('[data-testid="activity-history-item"]'));
  for (const row of rows) {
    const href = row.querySelector('a[href*="/gp/video/detail/"]')?.getAttribute("href") || "";
    const match = String(href).match(/\/gp\/video\/detail\/([A-Za-z0-9_-]+)/);
    if (!match || !wanted.has(match[1])) continue;
    const sibling = row.nextElementSibling;
    const existing = sibling
      ? sibling.querySelectorAll('[data-testid="activity-history-item-episode"]').length
      : 0;
    if (existing > 0) continue;
    // Only the episodes-watched badge is ever clicked; delete/account controls are untouched.
    const badge = row.querySelector('[data-testid^="wh-episodes-watched-"]');
    if (!badge) continue;
    const checkbox = badge.querySelector('input[type="checkbox"]:not([disabled])');
    if (checkbox) {
      if (!checkbox.checked) {
        checkbox.click();
        clicked += 1;
      }
      continue;
    }
    const control = badge.querySelector('button:not([disabled]), [role="button"]')
      || badge;
    const expanded = control.getAttribute("aria-expanded");
    if (expanded === "true") continue;
    control.click();
    clicked += 1;
  }
  return clicked;
}

function pagePrimeSeriesExpanded(titleIds) {
  const wanted = Array.from(new Set(Array.isArray(titleIds) ? titleIds : []));
  if (!wanted.length) return {};
  const rowsByGti = {};
  const expandedByGti = {};
  const rows = Array.from(document.querySelectorAll('[data-testid="activity-history-item"]'));
  for (const row of rows) {
    const href = row.querySelector('a[href*="/gp/video/detail/"]')?.getAttribute("href") || "";
    const match = String(href).match(/\/gp\/video\/detail\/([A-Za-z0-9_-]+)/);
    if (!match || !wanted.includes(match[1])) continue;
    const gti = match[1];
    rowsByGti[gti] = (rowsByGti[gti] || 0) + 1;
    const sibling = row.nextElementSibling;
    const count = sibling
      ? sibling.querySelectorAll('[data-testid="activity-history-item-episode"]').length
      : 0;
    if (count > 0) expandedByGti[gti] = (expandedByGti[gti] || 0) + 1;
  }
  for (const gti of wanted) {
    if ((expandedByGti[gti] || 0) < Math.max(1, rowsByGti[gti] || 0)) return null;
  }
  return expandedByGti;
}

function pagePrimeHistoryGrew(previousCount) {
  const root = document.querySelector('[data-testid="activity-history-items"]');
  if (!root) return null;
  const count = document.querySelectorAll('[data-testid="activity-history-item"]').length;
  const trigger = document.querySelector('[data-testid="infinite-scroll-trigger"]');
  let triggerPresent = false;
  if (trigger) {
    const style = getComputedStyle(trigger);
    triggerPresent = style.display !== "none" && style.visibility !== "hidden";
  }
  if (count > previousCount || !triggerPresent) return { count, triggerPresent };
  return null;
}

function pagePrimeHistoryStatus() {
  const root = document.querySelector('[data-testid="activity-history-items"]');
  const trigger = document.querySelector('[data-testid="infinite-scroll-trigger"]');
  let triggerPresent = false;
  if (trigger) {
    const style = getComputedStyle(trigger);
    triggerPresent = style.display !== "none" && style.visibility !== "hidden";
  }
  return {
    present: Boolean(root),
    itemCount: document.querySelectorAll('[data-testid="activity-history-item"]').length,
    triggerPresent,
  };
}

function pageScrollPrimeHistoryToEnd() {
  const trigger = document.querySelector('[data-testid="infinite-scroll-trigger"]');
  const height = Math.max(
    document.body?.scrollHeight || 0,
    document.documentElement?.scrollHeight || 0,
  );
  window.scrollTo(0, height);
  if (trigger && typeof trigger.scrollIntoView === "function") {
    trigger.scrollIntoView({ block: "end" });
  }
  window.dispatchEvent(new Event("scroll"));
  return {
    itemCount: document.querySelectorAll('[data-testid="activity-history-item"]').length,
    height,
  };
}

// ---------------------------------------------------------------------------

async function recognized(ctx, predicate, args, description, timeoutMs = 25000) {
  try {
    return await ctx.waitFor(predicate, args, {
      timeoutMs,
      intervalMs: 200,
      description,
    });
  } catch (error) {
    if (error?.name === "PageTimeout") return null;
    throw error;
  }
}

async function ensurePrimeHistoryReady(ctx, targetUrl) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await ctx.checkpoint();
    await ctx.guardCurrentUrl();
    const state = await recognized(ctx, pageDetectPrimeHistoryState, [], "the Prime Video watch history page");
    if (state && state.kind === "history") return;
    if (state && state.kind === "sign_in") {
      await ctx.pause("sign_in", SIGN_IN_MESSAGE);
      await ctx.navigate(targetUrl);
      continue;
    }
    if (state && state.kind === "challenge") {
      await ctx.pause("challenge", CHALLENGE_MESSAGE);
      await ctx.navigate(targetUrl);
      continue;
    }
    await ctx.pause("unexpected", UNEXPECTED_HISTORY_MESSAGE);
  }
  throw new Error("Prime Video watch history did not become available.");
}

async function readPrimeProfileName(ctx) {
  try {
    return await ctx.waitFor(pageReadPrimeProfile, [], {
      timeoutMs: 8000,
      intervalMs: 200,
      description: "the active Prime Video profile",
    });
  } catch (error) {
    if (error?.name === "PageTimeout") return "";
    throw error;
  }
}

async function confirmPrimeProfile(ctx, historyUrl) {
  for (let attempt = 0; attempt < 10; attempt += 1) {
    await ctx.checkpoint();
    const name = await readPrimeProfileName(ctx);
    if (!name) {
      await ctx.pause(
        "unexpected",
        "The active Prime Video profile could not be read. Check the working tab, choose a profile there, then click Resume.",
      );
      await ctx.navigate(historyUrl);
      await ensurePrimeHistoryReady(ctx, historyUrl);
      continue;
    }
    await ctx.pause(
      "confirm_profile",
      `Active Prime Video profile: "${name}". Confirm this is the profile you want to import, then click Resume to read only this profile's watch history. Click Stop to cancel.`,
    );
    const after = await readPrimeProfileName(ctx);
    if (after && after === name) return name;
    await ensurePrimeHistoryReady(ctx, historyUrl);
  }
  return null;
}

export function makeAmazonPrimeHistoryFlow(site, {
  id = "amazon.prime_video.watch_history",
  batchFlow = "amazon.prime_video.watch_history",
  source = "amazon.co.uk",
  label = "Prime Video history",
  buttonLabel = "Prime Video history",
  description = "Reads the watch history of the active Prime Video profile on Amazon.co.uk. Pauses for sign-in, checks and profile confirmation; never deletes history or changes account settings.",
  origins = [],
  maxItems = DEFAULT_PRIME_HISTORY_ITEM_LIMIT,
  useOptionItemLimit = false,
} = {}) {
  return {
    id,
    batchFlow,
    source,
    label,
    buttonLabel,
    description,
    origins,
    isAllowedUrl(url) {
      return site.isAllowedUrl(url);
    },

    async run(ctx, options = {}) {
      const requestedLimit = Number(options.fixtureItemLimit);
      const itemLimit = useOptionItemLimit
        && Number.isInteger(requestedLimit) && requestedLimit >= 1
        ? requestedLimit : maxItems;

      let finalStatus = "complete";
      let finalStopReason = null;
      const warnings = [];
      let unscannedRows = 0;
      const itemsByGti = new Map();
      const processedOccurrences = new Map();
      const signatureCounts = new Map();
      let rowCount = 0;
      let pageCount = 0;
      let profileName = "";
      let hitItemLimit = false;

      function itemEntries() {
        return Array.from(itemsByGti.values());
      }

      function dateRangeFor(entries) {
        const dates = [];
        for (const entry of entries) {
          if (entry.first) dates.push(entry.first);
          if (entry.last) dates.push(entry.last);
        }
        dates.sort();
        return dates.length ? { first: dates[0], last: dates[dates.length - 1] } : null;
      }

      function makeOutput() {
        const entries = itemEntries();
        const resources = entries.map((entry) => ({
          key: `video:${entry.gti}`,
          type: entry.isSeries ? "series" : "movie",
          name: entry.title,
          url: site.videoUrl(entry.gti),
        }));
        const interactions = entries.map((entry) => ({
          resource: `video:${entry.gti}`,
          kind: "watched",
          count: entry.count,
          first: entry.first,
          last: entry.last,
        }));
        const outputWarnings = [];
        for (const warning of warnings) {
          if (warning && !outputWarnings.includes(warning)) outputWarnings.push(warning);
        }
        if (
          (finalStatus === "partial" || finalStatus === "failed")
          && finalStopReason && !outputWarnings.includes(finalStopReason)
        ) {
          outputWarnings.push(finalStopReason);
        }
        return {
          flow: "amazon.prime_video.watch_history",
          status: finalStatus,
          stopReason: finalStatus === "complete" ? null : finalStopReason,
          warnings: outputWarnings,
          dateRange: dateRangeFor(entries),
          resources,
          interactions,
          memberships: [],
        };
      }

      function salvageOutput() {
        if (itemsByGti.size === 0) return null;
        if (finalStatus === "complete") {
          finalStatus = "partial";
          finalStopReason = "Stopped by user. Everything collected up to that point was kept.";
        }
        return makeOutput();
      }

      ctx.setPartialOutputProvider(salvageOutput);

      async function readHistoryPage() {
        let snapshot = await ctx.evaluate(pageExtractPrimeHistory, []);
        if (!snapshot || !snapshot.present) {
          throw new Error("The Prime Video watch history content could not be read.");
        }
        const expandTargets = Array.from(new Set(
          snapshot.items
            .filter((row) => row.isSeries && row.titleId
              && (row.badgeCount === null || row.badgeCount === undefined)
              && !(Number(row.expandedEpisodeCount) > 0))
            .map((row) => row.titleId),
        ));
        if (expandTargets.length) {
          const clicked = await ctx.evaluate(pageExpandPrimeSeries, [expandTargets]);
          if (clicked > 0) {
            try {
              await ctx.waitFor(pagePrimeSeriesExpanded, [expandTargets], {
                timeoutMs: 4000,
                intervalMs: 200,
                description: "expanded Prime Video episode rows",
              });
            } catch (error) {
              if (error?.name !== "PageTimeout") throw error;
            }
            snapshot = await ctx.evaluate(pageExtractPrimeHistory, []);
            if (!snapshot || !snapshot.present) {
              throw new Error("The Prime Video watch history content could not be read.");
            }
          }
        }
        const currentOccurrences = new Map();
        for (const row of snapshot.items) {
          const titleId = row.titleId ? String(row.titleId) : "";
          const title = String(row.title || "").replace(/\s+/g, " ").trim();
          const date = parseAmazonOrderDate(row.dateText);
          const signature = `${titleId}|${row.dateText}|${title}`;
          const occurrence = (currentOccurrences.get(signature) || 0) + 1;
          currentOccurrences.set(signature, occurrence);
          if (occurrence <= (processedOccurrences.get(signature) || 0)) continue;
          processedOccurrences.set(signature, occurrence);
          rowCount += 1;
          if (!titleId || !title || !date) {
            unscannedRows += 1;
            continue;
          }
          let countUnits = 1;
          if (row.isSeries) {
            if (Number.isInteger(row.badgeCount) && row.badgeCount > 0) {
              countUnits = row.badgeCount;
            } else if (Number.isInteger(row.expandedEpisodeCount) && row.expandedEpisodeCount > 0) {
              countUnits = row.expandedEpisodeCount;
            }
          }
          let entry = itemsByGti.get(titleId);
          if (!entry) {
            entry = {
              gti: titleId,
              title,
              isSeries: Boolean(row.isSeries),
              count: 0,
              first: null,
              last: null,
            };
            itemsByGti.set(titleId, entry);
          } else if (row.isSeries) {
            entry.isSeries = true;
          }
          entry.count += countUnits;
          if (!entry.first || date < entry.first) entry.first = date;
          if (!entry.last || date > entry.last) entry.last = date;
        }
        ctx.progress(
          `Read ${rowCount} Prime Video history ${rowCount === 1 ? "row" : "rows"} `
          + `(${itemsByGti.size} ${itemsByGti.size === 1 ? "title" : "titles"}).`,
          { pagesVisited: Math.max(1, pageCount), records: itemsByGti.size },
        );
        return snapshot;
      }

      async function waitForHistoryGrowth(ctx, previousCount) {
        try {
          return await ctx.waitFor(pagePrimeHistoryGrew, [previousCount], {
            timeoutMs: SCROLL_WAIT_MS,
            intervalMs: 400,
            description: "additional Prime Video watch history",
          });
        } catch (error) {
          if (error?.name === "PageTimeout") return null;
          throw error;
        }
      }

      ctx.progress("Opening Prime Video watch history in a visible working tab.");
      await ctx.openWorkingTab(site.historyUrl);
      await ensurePrimeHistoryReady(ctx, site.historyUrl);

      const rootReady = await recognized(ctx, pagePrimeHistoryRootPresent, [], "the Prime Video history list", 15000);
      if (!rootReady) {
        throw new Error("Prime Video watch history list did not load.");
      }

      profileName = await confirmPrimeProfile(ctx, site.historyUrl);
      if (!profileName) {
        throw new Error("The active Prime Video profile could not be confirmed.");
      }
      await ctx.navigate(site.historyUrl);
      await ensurePrimeHistoryReady(ctx, site.historyUrl);
      await ctx.waitFor(pagePrimeHistoryRootPresent, [], {
        timeoutMs: 15000,
        intervalMs: 200,
        description: "the Prime Video history list",
      });

      let snapshot = await readHistoryPage();
      if (!snapshot.items.length) {
        await ctx.sleep(1200);
        snapshot = await readHistoryPage();
        if (!snapshot.items.length) {
          const message = `No Prime Video watch-history items appeared for profile "${profileName}"; the history was treated as empty.`;
          warnings.push(message);
          ctx.warn(message);
        }
      }
      pageCount = 1;

      let stagnantRounds = 0;
      try {
        while (true) {
          await ctx.checkpoint();
          if (rowCount >= itemLimit) {
            hitItemLimit = true;
            break;
          }
          if (!snapshot.items.length) break;
          const beforeCount = snapshot.totalRows;
          await ctx.evaluate(pageScrollPrimeHistoryToEnd, []);
          const grew = await waitForHistoryGrowth(ctx, beforeCount);
          if (grew && grew.count > beforeCount) {
            stagnantRounds = 0;
            pageCount += 1;
            snapshot = await readHistoryPage();
            continue;
          }
          const status = await ctx.evaluate(pagePrimeHistoryStatus, []);
          if (status.itemCount > beforeCount) {
            stagnantRounds = 0;
            pageCount += 1;
            snapshot = await readHistoryPage();
            continue;
          }
          stagnantRounds += 1;
          if (!status.triggerPresent) {
            await ctx.sleep(800);
            const recheck = await ctx.evaluate(pagePrimeHistoryStatus, []);
            if (recheck.itemCount > beforeCount) {
              stagnantRounds = 0;
              pageCount += 1;
              snapshot = await readHistoryPage();
              continue;
            }
            break;
          }
          if (stagnantRounds >= STAGNANT_SCROLL_ROUNDS) break;
        }
      } catch (error) {
        if (error?.name === "RunStopped" && itemsByGti.size > 0) {
          const reason =
            `Stopped by user after reading ${rowCount} Prime Video history `
            + `${rowCount === 1 ? "row" : "rows"}; ${itemsByGti.size} `
            + `${itemsByGti.size === 1 ? "title was" : "titles were"} kept.`;
          finalStatus = "partial";
          finalStopReason = reason;
          ctx.markPartial(reason);
          ctx.progress(
            `Stopped; kept ${itemsByGti.size} ${itemsByGti.size === 1 ? "title" : "titles"} collected so far.`,
            { pagesVisited: Math.max(1, pageCount), records: itemsByGti.size },
          );
          return makeOutput();
        }
        throw error;
      }

      const reasons = [];
      if (hitItemLimit) {
        reasons.push(
          `Stopped at the ${itemLimit}-item history limit; ${rowCount} `
          + `${rowCount === 1 ? "row" : "rows"} and ${itemsByGti.size} `
          + `${itemsByGti.size === 1 ? "title were" : "titles were"} kept.`,
        );
      }
      if (unscannedRows > 0) {
        reasons.push(
          `${unscannedRows} history ${unscannedRows === 1 ? "row was" : "rows were"} skipped `
          + "because its title link or date could not be read.",
        );
      }
      finalStatus = reasons.length ? "partial" : "complete";
      finalStopReason = reasons.length ? reasons.join(" ") : null;
      if (finalStatus === "partial") ctx.markPartial(finalStopReason);

      ctx.progress(
        `Collected ${itemsByGti.size} Prime Video ${itemsByGti.size === 1 ? "title" : "titles"} `
        + `from ${rowCount} history ${rowCount === 1 ? "row" : "rows"} across ${pageCount} `
        + `${pageCount === 1 ? "scroll batch" : "scroll batches"} for profile "${profileName}".`,
        { pagesVisited: pageCount, records: itemsByGti.size },
      );
      return makeOutput();
    },
  };
}

export const PRIME_VIDEO_REAL_SITE = createPrimeVideoSite("https://www.amazon.co.uk");
export const AMAZON_PRIME_HISTORY_FLOW = makeAmazonPrimeHistoryFlow(PRIME_VIDEO_REAL_SITE, {
  origins: ["https://www.amazon.co.uk/*"],
});
