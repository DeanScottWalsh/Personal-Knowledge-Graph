// Amazon.co.uk standard wishlist flow (amazon.lists).
//
// Reads the visible standard wishlist pages linked from Your Lists and records
// product lists, Item entries and CONTAINS memberships. Alexa Shopping Lists are
// deliberately skipped and reported because their non-empty DOM is unsupported.

import {
  mapAmazonItemType,
  parseAmazonOrderDate,
  readCategoriesForProduct,
} from "./amazon_flow.js";

export const DEFAULT_LIST_PAGE_LIMIT = 100;
export const DEFAULT_LIST_CATEGORY_LOOKUP_LIMIT = 30;
const LOAD_MORE_WAIT_MS = 6000;

const SIGN_IN_MESSAGE =
  "Amazon is asking you to sign in. Sign in in the working tab, then click Resume.";
const CHALLENGE_MESSAGE =
  "Amazon asked for a check in the working tab. Complete the check in that tab, then click Resume.";
const UNEXPECTED_LISTS_MESSAGE =
  "The working tab did not show an Amazon.co.uk wishlist page. Check the tab, then click Resume.";

function listsPathAllowed(pathname) {
  const path = String(pathname || "").toLowerCase();
  if (path === "/hz/wishlist/ls" || path.startsWith("/hz/wishlist/ls/")) return true;
  if (/(?:^|\/)dp\/[a-z0-9]{10}(?:\/|$)/.test(path)) return true;
  if (/(?:^|\/)gp\/product\/[a-z0-9]{10}(?:\/|$)/.test(path)) return true;
  if (path.startsWith("/ap/")) return true;
  if (path.startsWith("/gp/sign-in") || path.startsWith("/gp/register")) return true;
  if (path.startsWith("/errors/validatecaptcha")) return true;
  return false;
}

export function createAmazonListsSite(origin, { resourceOrigin = origin } = {}) {
  const base = String(origin || "").replace(/\/+$/, "");
  const resourceBase = String(resourceOrigin || origin).replace(/\/+$/, "");
  const parsed = new URL(base);
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("The Amazon lists site origin must use http or https.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("The Amazon lists site origin must not contain credentials.");
  }
  return {
    origin: parsed.origin,
    listsUrl: `${parsed.origin}/hz/wishlist/ls`,
    listPageUrl(listId) {
      return `${parsed.origin}/hz/wishlist/ls/${encodeURIComponent(listId)}`;
    },
    listUrl(listId) {
      return `${resourceBase}/hz/wishlist/ls/${encodeURIComponent(listId)}`;
    },
    productPageUrl(asin) {
      return `${parsed.origin}/dp/${encodeURIComponent(asin)}`;
    },
    productUrl(asin) {
      return `${resourceBase}/dp/${encodeURIComponent(asin)}`;
    },
    isAllowedUrl(url) {
      try {
        const candidate = new URL(url);
        if (candidate.username || candidate.password) return false;
        return candidate.origin === parsed.origin && listsPathAllowed(candidate.pathname);
      } catch {
        return false;
      }
    },
  };
}

// ---------------------------------------------------------------------------
// Self-contained page functions (serialized into the working tab)

function pageDetectListsState() {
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
  const marker = document.querySelector(
    '#wishlist-page, #profile-list-name, a[id^="wl-list-link-"]',
  );
  const pathIsLists = path === "/hz/wishlist/ls" || path.startsWith("/hz/wishlist/ls/");
  if (marker || (pathIsLists && document.readyState === "complete")) return { kind: "lists" };
  if (document.readyState === "complete") return { kind: "other" };
  return null;
}

function pageReadWishlistLinks() {
  const standard = [];
  const seen = new Set();
  let alexaCount = 0;
  const anchors = Array.from(document.querySelectorAll('a[id^="wl-list-link-"], a[href*="/hz/wishlist/ls"], a[href*="/gp/alexa-shopping-list"]'));
  for (const anchor of anchors) {
    const href = anchor.href || anchor.getAttribute("href") || "";
    if (!href) continue;
    let parsed;
    try {
      parsed = new URL(href, location.href);
    } catch {
      continue;
    }
    const path = parsed.pathname;
    if (path.startsWith("/gp/alexa-shopping-list")) {
      if (anchor.id && anchor.id.startsWith("wl-list-link-")) alexaCount += 1;
      continue;
    }
    const match = path.match(/^\/hz\/wishlist\/ls\/([A-Za-z0-9_-]{1,80})\/?$/);
    if (!match) continue;
    const listId = match[1];
    if (seen.has(listId)) continue;
    seen.add(listId);
    const titleEl = anchor.querySelector('[id^="wl-list-entry-title-"]');
    const name = (
      (titleEl?.textContent || "").replace(/\s+/g, " ").trim()
      || (anchor.textContent || "").replace(/\s+/g, " ").trim()
    );
    standard.push({ listId, name, href: parsed.href });
  }
  return { standard, alexaCount, present: Boolean(document.querySelector("#wishlist-page, a[id^=\"wl-list-link-\"]")) };
}

function pageCurrentWishlistTarget() {
  const nameEl = document.querySelector("#profile-list-name");
  if (!nameEl && !document.querySelector("#wishlist-page")) return null;
  let listId = null;
  const pathMatch = location.pathname.match(/^\/hz\/wishlist\/ls\/([A-Za-z0-9_-]{1,80})\/?$/);
  if (pathMatch) listId = pathMatch[1];
  if (!listId) {
    const link = document.querySelector('#wishlist-page a[href*="/dp/"]');
    if (link) {
      try {
        const url = new URL(link.href, location.href);
        const colid = url.searchParams.get("colid");
        if (colid && /^[A-Za-z0-9_-]{1,80}$/.test(colid)) listId = colid;
      } catch {
        // Ignore malformed item links.
      }
    }
  }
  if (!listId) return null;
  return {
    listId,
    name: (nameEl?.textContent || "").replace(/\s+/g, " ").trim(),
    href: new URL(location.href).href,
  };
}

function pageExtractWishlist() {
  const root = document.querySelector("#wishlist-page") || document.body;
  if (!root) return { present: false, name: "", items: [], totalRows: 0 };
  const name = (document.querySelector("#profile-list-name")?.textContent || "")
    .replace(/\s+/g, " ").trim();
  const itemNodes = Array.from(root.querySelectorAll("[data-itemid]")).filter((element) => {
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  });
  const items = itemNodes.map((row) => {
    const itemId = row.getAttribute("data-itemid") || "";
    const links = Array.from(row.querySelectorAll("a[href]"));
    let asin = null;
    let title = "";
    for (const link of links) {
      const href = link.getAttribute("href") || "";
      const asinMatch = href.match(/(?:\/dp\/|\/gp\/product\/)([A-Z0-9]{10})(?:[/?#]|$)/);
      if (asinMatch && !asin) asin = asinMatch[1];
      if (!asinMatch) continue;
      const candidates = [
        (link.textContent || "").replace(/\s+/g, " ").trim(),
        (link.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim(),
        (link.querySelector("img")?.alt || "").replace(/\s+/g, " ").trim(),
      ];
      for (const candidate of candidates) {
        if (candidate && candidate.length > title.length) title = candidate;
      }
    }
    const nameEl = row.querySelector('[id^="itemName_"]');
    if (nameEl) {
      const fromName = (nameEl.textContent || "").replace(/\s+/g, " ").trim();
      if (fromName) title = fromName;
    }
    if (!title) {
      title = (row.querySelector("img")?.alt || "").replace(/\s+/g, " ").trim();
    }
    if (!asin) {
      const params = row.getAttribute("data-reposition-action-params") || "";
      const asinMatch = params.match(/ASIN:([A-Z0-9]{10})/);
      if (asinMatch) asin = asinMatch[1];
    }
    const addedEl = row.querySelector('[id^="itemAddedDate_"]');
    const quantityEl = row.querySelector('[id^="itemQuantityRow_"]');
    let addedText = (addedEl?.textContent || "").replace(/\s+/g, " ").trim();
    if (!addedText) {
      const rowText = (row.innerText || "").replace(/\s+/g, " ");
      const match = rowText.match(/Item added\s+\d{1,2}\s+[A-Za-z]+\s+\d{4}/i);
      if (match) addedText = match[0];
    }
    return {
      itemId,
      asin,
      title,
      addedText,
      quantityText: (quantityEl?.textContent || "").replace(/\s+/g, " ").trim(),
    };
  });
  return { present: true, name, items, totalRows: items.length };
}

function pageWishlistNext() {
  const root = document.querySelector("#wishlist-page") || document.body;
  const nextAnchor = document.querySelector(
    '.a-pagination li.a-last:not(.a-disabled) a[href], '
    + '#wishlist-page .a-pagination li.a-last:not(.a-disabled) a[href]',
  );
  if (nextAnchor) {
    const rect = nextAnchor.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const href = nextAnchor.href || nextAnchor.getAttribute("href") || "";
      if (href) return { kind: "link", href };
    }
  }
  const buttons = Array.from(root.querySelectorAll("button")).filter((button) => {
    if (button.disabled) return false;
    const text = (button.textContent || "").replace(/\s+/g, " ").trim();
    if (!/^(load more|show more)$/i.test(text)) return false;
    const rect = button.getBoundingClientRect();
    const style = getComputedStyle(button);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  });
  if (buttons.length) return { kind: "button" };
  return null;
}

function pageClickWishlistLoadMore() {
  const root = document.querySelector("#wishlist-page") || document.body;
  const button = Array.from(root.querySelectorAll("button")).find((candidate) => {
    if (candidate.disabled) return false;
    const text = (candidate.textContent || "").replace(/\s+/g, " ").trim();
    if (!/^(load more|show more)$/i.test(text)) return false;
    const rect = candidate.getBoundingClientRect();
    const style = getComputedStyle(candidate);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  });
  if (!button) return false;
  button.click();
  return true;
}

function pageWishlistVisibleCount() {
  const root = document.querySelector("#wishlist-page") || document.body;
  return Array.from(root.querySelectorAll("[data-itemid]")).filter((element) => {
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  }).length;
}

function pageWishlistItemGrew(previousCount) {
  const root = document.querySelector("#wishlist-page") || document.body;
  const count = Array.from(root.querySelectorAll("[data-itemid]")).filter((element) => {
    const rect = element.getBoundingClientRect();
    const style = getComputedStyle(element);
    return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
  }).length;
  return count > previousCount ? { count } : null;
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

async function ensureListsReady(ctx, targetUrl) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await ctx.checkpoint();
    await ctx.guardCurrentUrl();
    const state = await recognized(ctx, pageDetectListsState, [], "the Amazon wishlists page");
    if (state && state.kind === "lists") return;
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
    await ctx.pause("unexpected", UNEXPECTED_LISTS_MESSAGE);
  }
  throw new Error("Amazon wishlist page did not become available.");
}

export function makeAmazonListsFlow(site, {
  id = "amazon.lists",
  batchFlow = "amazon.lists",
  source = "amazon.co.uk",
  label = "Amazon lists",
  buttonLabel = "Amazon lists",
  description = "Reads standard Amazon.co.uk wishlists, their item links, added dates and quantities, and records list memberships. Alexa Shopping Lists are skipped and reported. Pauses for sign-in or checks; never edits or reorders lists.",
  origins = [],
  maxPages = DEFAULT_LIST_PAGE_LIMIT,
  categoryLookupLimit = DEFAULT_LIST_CATEGORY_LOOKUP_LIMIT,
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

    async run(ctx) {
      const lists = new Map();
      const products = new Map();
      const warnings = [];
      let pageCount = 0;
      let rowCount = 0;
      let unreadableRows = 0;
      let unreadableDates = 0;
      let alexaSkipped = 0;
      let capHit = false;
      let abortedReason = null;
      let finalStatus = "complete";
      let finalStopReason = null;
      let categoriesStarted = false;
      let categoriesFinished = false;

      function productEntries() {
        return Array.from(products.values());
      }

      function membershipRecords() {
        const records = [];
        for (const list of lists.values()) {
          for (const [asin, membership] of list.memberships.entries()) {
            const record = { list: `list:${list.id}`, item: `product:${asin}` };
            if (membership.dateAdded) record.dateAdded = membership.dateAdded;
            if (membership.quantity) record.quantity = membership.quantity;
            records.push(record);
          }
        }
        return records;
      }

      function dateRangeFor(records) {
        const dates = [];
        for (const record of records) {
          if (record.dateAdded) dates.push(record.dateAdded);
        }
        dates.sort();
        return dates.length ? { first: dates[0], last: dates[dates.length - 1] } : null;
      }

      function makeOutput() {
        const records = membershipRecords();
        const resources = [];
        for (const list of lists.values()) {
          resources.push({
            key: `list:${list.id}`,
            type: "productList",
            name: list.name,
            url: site.listUrl(list.id),
          });
        }
        for (const entry of productEntries()) {
          const resource = {
            key: `product:${entry.asin}`,
            type: entry.itemType || "other",
            name: entry.name,
            url: site.productUrl(entry.asin),
          };
          if (Array.isArray(entry.categories) && entry.categories.length) {
            resource.categories = [...entry.categories];
          }
          resources.push(resource);
        }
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
          flow: "amazon.lists",
          status: finalStatus,
          stopReason: finalStatus === "complete" ? null : finalStopReason,
          warnings: outputWarnings,
          dateRange: dateRangeFor(records),
          resources,
          interactions: [],
          memberships: records,
        };
      }

      function salvageOutput() {
        if (lists.size === 0 && products.size === 0) return null;
        if (finalStatus === "complete") {
          finalStatus = "partial";
          finalStopReason = "Stopped by user. Everything collected up to that point was kept.";
        }
        if (categoriesStarted && !categoriesFinished) {
          const message = "Category lookups were stopped before completion; collected lists were kept.";
          if (!warnings.includes(message)) warnings.push(message);
        }
        return makeOutput();
      }

      ctx.setPartialOutputProvider(salvageOutput);

      function parseAddedDate(text) {
        const raw = String(text || "").replace(/\s+/g, " ").trim();
        if (!raw) return { present: false, date: null };
        const match = raw.match(/Item added\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})/i)
          || raw.match(/(\d{1,2}\s+[A-Za-z]+\s+\d{4})/);
        const date = parseAmazonOrderDate(match ? match[1] : raw);
        return { present: true, date };
      }

      function parseQuantity(text) {
        const raw = String(text || "").replace(/\s+/g, " ").trim();
        if (!raw) return null;
        const match = raw.match(/(?:quantity|qty)\.?\s*:?\s*(\d{1,7})/i);
        if (!match) return null;
        const value = Number(match[1]);
        return Number.isInteger(value) && value >= 1 && value <= 1000000 ? value : null;
      }

      function emitProgress(message = "") {
        if (message) {
          ctx.progress(message, { pagesVisited: Math.max(1, pageCount), records: products.size });
        } else {
          ctx.progress(
            `Read ${lists.size} wishlist${lists.size === 1 ? "" : "s"} and `
            + `${products.size} item${products.size === 1 ? "" : "s"} across ${pageCount} page`
            + `${pageCount === 1 ? "" : "s"}.`,
            { pagesVisited: Math.max(1, pageCount), records: products.size },
          );
        }
      }

      async function readCurrentListPage(listId, fallbackName) {
        const snapshot = await ctx.evaluate(pageExtractWishlist, []);
        if (!snapshot || !snapshot.present) {
          throw new Error("The Amazon wishlist page content could not be read.");
        }
        let list = lists.get(listId);
        if (!list) {
          list = {
            id: listId,
            name: snapshot.name || fallbackName || `Amazon list ${listId}`,
            memberships: new Map(),
            seenItemIds: new Set(),
          };
          lists.set(listId, list);
        } else {
          if ((!list.name || list.name === `Amazon list ${listId}`) && snapshot.name) {
            list.name = snapshot.name;
          }
          if (fallbackName && list.name === `Amazon list ${listId}`) list.name = fallbackName;
        }
        for (const row of snapshot.items) {
          const rowKey = row.itemId || `${row.asin || ""}|${row.title || ""}`;
          if (list.seenItemIds.has(rowKey)) continue;
          list.seenItemIds.add(rowKey);
          rowCount += 1;
          const asin = String(row.asin || "").trim().toUpperCase();
          const name = String(row.title || "").replace(/\s+/g, " ").trim().slice(0, 500);
          if (!/^[A-Z0-9]{10}$/.test(asin) || !name) {
            unreadableRows += 1;
            continue;
          }
          const added = parseAddedDate(row.addedText);
          if (added.present && !added.date) unreadableDates += 1;
          const quantity = parseQuantity(row.quantityText);
          if (!products.has(asin)) products.set(asin, { asin, name });
          if (!list.memberships.has(asin)) {
            const membership = {};
            if (added.date) membership.dateAdded = added.date;
            if (quantity) membership.quantity = quantity;
            list.memberships.set(asin, membership);
          }
        }
        emitProgress(
          `Read ${snapshot.totalRows} visible row${snapshot.totalRows === 1 ? "" : "s"} `
          + `from "${list.name}" (${products.size} item${products.size === 1 ? "" : "s"}).`,
        );
        return snapshot;
      }

      async function readList(target) {
        let targetUrl = site.listPageUrl(target.listId);
        await ctx.navigate(targetUrl);
        await ensureListsReady(ctx, targetUrl);
        let pagesForList = 0;
        while (true) {
          await ctx.checkpoint();
          pagesForList += 1;
          pageCount += 1;
          await readCurrentListPage(target.listId, target.name);
          const next = await ctx.evaluate(pageWishlistNext, []);
          if (!next || !next.kind) break;
          if (pagesForList >= maxPages) {
            capHit = true;
            break;
          }
          if (next.kind === "link") {
            if (!site.isAllowedUrl(next.href)) {
              abortedReason = `Amazon showed a wishlist next-page link outside the allowed wishlist pages; collected lists were kept.`;
              warnings.push(abortedReason);
              ctx.warn(abortedReason);
              return;
            }
            targetUrl = next.href;
            await ctx.navigate(targetUrl);
            await ensureListsReady(ctx, targetUrl);
            continue;
          }
          if (next.kind === "button") {
            const before = await ctx.evaluate(pageWishlistVisibleCount, []);
            const clicked = await ctx.evaluate(pageClickWishlistLoadMore, []);
            if (!clicked) break;
            let grew = false;
            try {
              await ctx.waitFor(pageWishlistItemGrew, [before], {
                timeoutMs: LOAD_MORE_WAIT_MS,
                intervalMs: 300,
                description: "additional wishlist items",
              });
              grew = true;
            } catch (error) {
              if (error?.name !== "PageTimeout") throw error;
            }
            if (!grew) {
              const message = `Load more on wishlist "${lists.get(target.listId)?.name || target.listId}" did not add items; the list ended there.`;
              warnings.push(message);
              ctx.warn(message);
              break;
            }
            continue;
          }
          break;
        }
      }

      async function enrichCategories() {
        if (!Number.isFinite(categoryLookupLimit) || categoryLookupLimit <= 0) return;
        const entries = productEntries();
        if (!entries.length) return;
        categoriesStarted = true;
        const lookupCount = Math.min(entries.length, categoryLookupLimit);
        ctx.log(
          `Reading Amazon categories for ${lookupCount} wishlist product `
          + `${lookupCount === 1 ? "page" : "pages"}.`,
        );
        let missed = 0;
        for (let index = 0; index < lookupCount; index += 1) {
          await ctx.checkpoint();
          const entry = entries[index];
          emitProgress(`Reading Amazon categories ${index + 1}/${lookupCount}...`);
          const categories = await readCategoriesForProduct(
            ctx, site.productPageUrl(entry.asin),
          );
          if (Array.isArray(categories) && categories.length) {
            const parsed = categories
              .map((item) => String(item || "").replace(/\s+/g, " ").trim().slice(0, 80))
              .filter(Boolean)
              .slice(0, 8);
            const itemType = mapAmazonItemType(parsed);
            entry.categories = itemType === "book" ? parsed : parsed.slice(0, 2);
            entry.itemType = itemType;
          } else {
            missed += 1;
          }
          await ctx.sleep(150);
        }
        if (entries.length > lookupCount) {
          const message = `Categories were read for the ${lookupCount} most recent products; `
            + `${entries.length - lookupCount} other wishlist products were not enriched.`;
          warnings.push(message);
          ctx.warn(message);
        }
        if (missed > 0) {
          const message = `Categories could not be read for ${missed} of ${lookupCount} product lookups.`;
          warnings.push(message);
          ctx.warn(message);
        }
        categoriesFinished = true;
      }

      ctx.progress("Opening Amazon.co.uk Your Lists in a visible working tab.");
      await ctx.openWorkingTab(site.listsUrl);
      await ensureListsReady(ctx, site.listsUrl);

      const hub = await ctx.evaluate(pageReadWishlistLinks, []);
      let targets = Array.isArray(hub?.standard) ? hub.standard : [];
      alexaSkipped = Math.max(0, Number(hub?.alexaCount || 0));
      if (!targets.length) {
        const current = await ctx.evaluate(pageCurrentWishlistTarget, []);
        if (current && current.listId) targets = [current];
      }
      if (!targets.length && alexaSkipped === 0) {
        const message = "No standard Amazon wishlists were found on the lists page.";
        warnings.push(message);
        ctx.warn(message);
      }

      try {
        for (const target of targets) {
          await ctx.checkpoint();
          await readList(target);
        }
      } catch (error) {
        if (error?.name === "RunStopped" && (lists.size > 0 || products.size > 0)) {
          const reason =
            `Stopped by user after reading ${lists.size} wishlist${lists.size === 1 ? "" : "s"} `
            + `and ${products.size} item${products.size === 1 ? "" : "s"}; collected data was kept.`;
          finalStatus = "partial";
          finalStopReason = reason;
          ctx.markPartial(reason);
          emitProgress();
          return makeOutput();
        }
        throw error;
      }

      await enrichCategories();

      if (alexaSkipped > 0) {
        const message =
          `${alexaSkipped} Alexa Shopping List link${alexaSkipped === 1 ? " was" : "s were"} skipped `
          + "because Alexa lists are not supported.";
        ctx.warn(message);
      }
      if (unreadableDates > 0) {
        const message =
          `${unreadableDates} wishlist added date${unreadableDates === 1 ? " was" : "s were"} `
          + "not parsed and were left out.";
        warnings.push(message);
        ctx.warn(message);
      }

      const reasons = [];
      if (alexaSkipped > 0) {
        reasons.push(
          `${alexaSkipped} Alexa Shopping List link${alexaSkipped === 1 ? " was" : "s were"} `
          + "skipped because Alexa lists are not supported.",
        );
      }
      if (unreadableRows > 0) {
        reasons.push(
          `${unreadableRows} wishlist ${unreadableRows === 1 ? "row was" : "rows were"} skipped `
          + "because its product link or title could not be read.",
        );
      }
      if (capHit) {
        reasons.push(
          `Stopped at the ${maxPages}-page wishlist limit; collected lists were kept.`,
        );
      }
      if (abortedReason) reasons.push(abortedReason);
      finalStatus = reasons.length ? "partial" : "complete";
      finalStopReason = reasons.length ? reasons.join(" ") : null;
      if (finalStatus === "partial") ctx.markPartial(finalStopReason);

      const recordCount = membershipRecords().length;
      emitProgress(
        `Collected ${lists.size} wishlist${lists.size === 1 ? "" : "s"}, `
        + `${products.size} item${products.size === 1 ? "" : "s"} and ${recordCount} `
        + `membership${recordCount === 1 ? "" : "s"}.`,
      );
      return makeOutput();
    },
  };
}

export const AMAZON_LISTS_REAL_SITE = createAmazonListsSite("https://www.amazon.co.uk");
export const AMAZON_LISTS_FLOW = makeAmazonListsFlow(AMAZON_LISTS_REAL_SITE, {
  origins: ["https://www.amazon.co.uk/*"],
});
