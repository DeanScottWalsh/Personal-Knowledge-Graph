// Amazon.co.uk orders flow.
//
// Reads visible order-history pages only. The same flow logic runs against the
// real Amazon site and against harmless local fixture pages in the developer
// smoke test. All page functions are self-contained because they are serialized
// into chrome.scripting.executeScript.

export const DEFAULT_ORDERS_PAGE_LIMIT = 100;
export const ORDERS_PAGE_LIMIT_STEP = 100;
export const DEFAULT_CATEGORY_LOOKUP_LIMIT = 30;

const SIGN_IN_MESSAGE =
  "Amazon is asking you to sign in. Sign in in the working tab, then click Resume.";
const CHALLENGE_MESSAGE =
  "Amazon asked for a check in the working tab. Complete the check in that tab, then click Resume.";
const UNEXPECTED_ORDERS_MESSAGE =
  "The working tab did not show the Amazon.co.uk orders page. Check the tab, then click Resume.";

function amazonPathAllowed(pathname) {
  const path = String(pathname || "").toLowerCase();
  if (path === "/gp/css/order-history" || path.startsWith("/gp/css/order-history/")) return true;
  if (path === "/your-orders/orders" || path.startsWith("/your-orders/orders/")) return true;
  if (/(?:^|\/)dp\/[a-z0-9]{10}(?:\/|$)/.test(path)) return true;
  if (/(?:^|\/)gp\/product\/[a-z0-9]{10}(?:\/|$)/.test(path)) return true;
  if (path.startsWith("/ap/")) return true;
  if (path.startsWith("/gp/sign-in") || path.startsWith("/gp/register")) return true;
  if (path.startsWith("/errors/validatecaptcha")) return true;
  return false;
}

export function createAmazonSite(origin, { resourceOrigin = origin } = {}) {
  const base = String(origin || "").replace(/\/+$/, "");
  const resourceBase = String(resourceOrigin || origin).replace(/\/+$/, "");
  const parsed = new URL(base);
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("The Amazon site origin must use http or https.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("The Amazon site origin must not contain credentials.");
  }
  return {
    origin: parsed.origin,
    ordersUrl: `${parsed.origin}/gp/css/order-history`,
    ordersFilterUrl(filterValue) {
      return `${parsed.origin}/your-orders/orders?timeFilter=${encodeURIComponent(filterValue)}`;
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
        return candidate.origin === parsed.origin && amazonPathAllowed(candidate.pathname);
      } catch {
        return false;
      }
    },
  };
}

const MONTHS = {
  january: 1, jan: 1,
  february: 2, feb: 2,
  march: 3, mar: 3,
  april: 4, apr: 4,
  may: 5,
  june: 6, jun: 6,
  july: 7, jul: 7,
  august: 8, aug: 8,
  september: 9, sep: 9, sept: 9,
  october: 10, oct: 10,
  november: 11, nov: 11,
  december: 12, dec: 12,
};

export function mapAmazonItemType(categories) {
  const first = Array.isArray(categories) && categories.length
    ? String(categories[0] || "").toLowerCase() : "";
  if (!first) return "other";
  if (/(?:electronic|computer|mobile phone|camera|photo|tv|audio|video game|smart home|device)/.test(first)) {
    return "device";
  }
  if (/(?:cloth|fashion|shoe|jewel|watch|luggage|bag|accessor)/.test(first)) return "clothing";
  if (/(?:health|beauty|personal care|drugstore|wellness)/.test(first)) return "health";
  if (/(?:home|kitchen|garden|furniture|lighting|household|appliance|diy|tools)/.test(first)) {
    return "household";
  }
  if (/(?:grocery|food|drink|beverage)/.test(first)) return "grocery";
  if (/(?:book|kindle|audible|comics|magazine)/.test(first)) return "book";
  return "other";
}

export function parseAmazonOrderDate(text) {
  const match = /^(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})$/.exec(String(text || "").trim());
  if (!match) return null;
  const month = MONTHS[match[2].toLowerCase()];
  if (!month) return null;
  const day = Number(match[1]);
  const year = Number(match[3]);
  const parsed = new Date(Date.UTC(year, month - 1, day));
  if (
    parsed.getUTCFullYear() !== year
    || parsed.getUTCMonth() !== month - 1
    || parsed.getUTCDate() !== day
  ) {
    return null;
  }
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

// ---------------------------------------------------------------------------
// Self-contained page functions (serialized into the working tab)

function pageDetectProductState() {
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
    "#wayfinding-breadcrumbs_feature_div, #wayfinding-breadcrumbs_container, "
    + "#productTitle, #dp-container, #centerCol",
  );
  if (marker) return { kind: "product" };
  if (document.readyState === "complete") return { kind: "other" };
  return null;
}

function pageExtractProductCategories() {
  const containers = [
    document.querySelector("#wayfinding-breadcrumbs_feature_div"),
    document.querySelector("#wayfinding-breadcrumbs_container"),
    document.querySelector(".a-breadcrumb"),
  ].filter(Boolean);
  for (const container of containers) {
    let names = Array.from(container.querySelectorAll("a"))
      .map((anchor) => (anchor.textContent || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    if (!names.length) {
      names = Array.from(container.querySelectorAll("li"))
        .map((item) => (item.textContent || "").replace(/\s+/g, " ").trim())
        .filter((text) => text && !/^[\u203a\u00bb>\/|•-]+$/.test(text));
    }
    if (names.length) {
      return names.slice(0, 8);
    }
  }
  return [];
}

function pageDetectOrdersState() {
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

  const filter = document.querySelector("#time-filter, form.js-time-filter-form");
  const card = document.querySelector(".order-card.js-order-card, .order-card");
  const pathIsOrders = path === "/gp/css/order-history"
    || path.startsWith("/gp/css/order-history/")
    || path === "/your-orders/orders"
    || path.startsWith("/your-orders/orders/");
  const title = (document.title || "").toLowerCase();
  const heading = (document.querySelector("h1")?.textContent || "").toLowerCase();
  if (filter || card) return { kind: "orders" };
  if (
    pathIsOrders && document.readyState === "complete"
    && (title.includes("your orders") || heading.includes("your orders"))
  ) {
    return { kind: "orders" };
  }
  if (document.readyState === "complete") return { kind: "other" };
  return null;
}

function pageReadOrderFilters() {
  const select = document.querySelector("#time-filter");
  if (!select) return [];
  const values = Array.from(select.options || [])
    .filter((option) => !option.disabled)
    .map((option) => String(option.value || "").trim())
    .filter((value) => /^year-\d{4}$/.test(value));
  return Array.from(new Set(values));
}

function pageExtractOrders() {
  const main = document.querySelector("#a-page") || document.body;
  const filter = document.querySelector("#time-filter, form.js-time-filter-form");
  let cards = Array.from(document.querySelectorAll(".order-card.js-order-card"));
  if (!cards.length) cards = Array.from(document.querySelectorAll(".order-card"));

  const mainText = (main?.innerText || main?.textContent || "").replace(/\s+/g, " ");
  const hasNoOrders = /no orders|didn't place|did not place|haven't placed|nothing here|nothing to see/i
    .test(mainText);
  const pathIsOrders = location.pathname.toLowerCase().startsWith("/your-orders/orders")
    || location.pathname.toLowerCase().startsWith("/gp/css/order-history");
  const present = Boolean(
    filter || cards.length
    || (pathIsOrders && /your orders/i.test(document.title || "")),
  );

  const cardRecords = cards.map((card) => {
    let dateText = "";
    const labels = Array.from(card.querySelectorAll("span, div")).filter(
      (element) => element.children.length === 0
        && /^order placed$/i.test((element.textContent || "").trim()),
    );
    for (const label of labels) {
      const next = label.parentElement?.nextElementSibling;
      if (!next) continue;
      const candidate = (next.textContent || "").replace(/\s+/g, " ").trim();
      const match = candidate.match(/\b(\d{1,2}\s+[A-Za-z]+\s+\d{4})\b/);
      if (match) {
        dateText = match[1];
        break;
      }
    }
    if (!dateText) {
      // Some order cards (for example subscription orders) label the date
      // "Subscription charged on" instead of "Order placed". The date is still
      // in the order header, so fall back to the first date visible there.
      const header = card.querySelector(".order-header") || card;
      const headerText = (header.innerText || header.textContent || "").replace(/\s+/g, " ");
      const match = headerText.match(/\b(\d{1,2}\s+[A-Za-z]+\s+\d{4})\b/);
      if (match) dateText = match[1];
    }
    if (!dateText) {
      const text = (card.innerText || card.textContent || "").replace(/\s+/g, " ");
      const match = text.match(/Order\s+placed\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})/i);
      if (match) dateText = match[1];
    }

    const boxes = Array.from(card.querySelectorAll(".delivery-box"));
    const scopes = boxes.length ? boxes : [card];
    const names = new Map();
    const linkedAsins = new Set();
    const priority = { text: 3, aria: 2, alt: 1 };
    for (const scope of scopes) {
      const links = Array.from(scope.querySelectorAll("a[href]"));
      for (const link of links) {
        const href = link.getAttribute("href") || "";
        const match = href.match(/(?:\/dp\/|\/gp\/product\/)([A-Z0-9]{10})(?:[/?#]|$)/);
        if (!match) continue;
        const asin = match[1];
        linkedAsins.add(asin);
        const text = (link.textContent || "").replace(/\s+/g, " ").trim();
        const img = link.querySelector("img");
        const alt = (img?.alt || "").replace(/\s+/g, " ").trim();
        const aria = (link.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
        const candidates = [
          text ? { name: text, source: "text" } : null,
          aria ? { name: aria, source: "aria" } : null,
          alt ? { name: alt, source: "alt" } : null,
        ].filter(Boolean);
        for (const candidate of candidates) {
          const existing = names.get(asin);
          const candidatePriority = priority[candidate.source];
          const existingPriority = existing ? priority[existing.source] : 0;
          if (
            !existing
            || candidatePriority > existingPriority
            || (candidatePriority === existingPriority
              && candidate.name.length > existing.name.length)
          ) {
            names.set(asin, candidate);
          }
        }
      }
    }
    const products = Array.from(names.entries()).map(([asin, entry]) => ({
      asin,
      name: entry.name,
    }));
    return {
      dateText,
      products,
      linkedAsins: Array.from(linkedAsins),
    };
  });

  let nextHref = null;
  const nextAnchor = document.querySelector(
    '.a-pagination li.a-last:not(.a-disabled) a[href], '
    + '.a-pagination .a-last:not(.a-disabled) a[href], '
    + 'li.a-last:not(.a-disabled) a[href]',
  );
  if (nextAnchor) {
    nextHref = nextAnchor.href || nextAnchor.getAttribute("href") || null;
    if (nextHref && !/^https?:/i.test(nextHref)) nextHref = null;
  }

  return {
    present,
    hasNoOrders,
    cards: cardRecords,
    nextHref,
    totalCards: cards.length,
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

async function ensureOrdersReady(ctx, targetUrl) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await ctx.checkpoint();
    await ctx.guardCurrentUrl();
    const state = await recognized(ctx, pageDetectOrdersState, [], "the Amazon orders page");
    if (state && state.kind === "orders") return;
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
    await ctx.pause("unexpected", UNEXPECTED_ORDERS_MESSAGE);
  }
  throw new Error("Amazon orders page did not become available.");
}

export async function readCategoriesForProduct(ctx, productUrl) {
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      await ctx.navigate(productUrl);
    } catch (error) {
      if (error?.name === "PageTimeout") return null;
      throw error;
    }
    let state;
    try {
      state = await ctx.waitFor(pageDetectProductState, [], {
        timeoutMs: 10000,
        intervalMs: 250,
        description: "the Amazon product page",
      });
    } catch (error) {
      if (error?.name === "PageTimeout") return null;
      throw error;
    }
    if (state && state.kind === "product") {
      await ctx.sleep(150);
      const categories = await ctx.evaluate(pageExtractProductCategories, []);
      return Array.isArray(categories)
        ? categories.map((item) => String(item || "").trim()).filter(Boolean).slice(0, 8)
        : [];
    }
    if (state && state.kind === "sign_in") {
      await ctx.pause("sign_in", SIGN_IN_MESSAGE);
      continue;
    }
    if (state && state.kind === "challenge") {
      await ctx.pause("challenge", CHALLENGE_MESSAGE);
      continue;
    }
    return null;
  }
  return null;
}

export function makeAmazonOrdersFlow(site, {
  id = "amazon.orders",
  batchFlow = "amazon.orders",
  source = "amazon.co.uk",
  label = "Amazon orders",
  buttonLabel = "Amazon orders",
  description = "Reads the order cards, year filters and product-page categories of your Amazon.co.uk order history and records purchased items. Pauses for sign-in or checks; does not open order details or change account settings.",
  origins = [],
  maxPages = DEFAULT_ORDERS_PAGE_LIMIT,
  useOptionPageLimit = false,
  categoryLookupLimit = DEFAULT_CATEGORY_LOOKUP_LIMIT,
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
      const requestedPageLimit = Number(options.fixturePageLimit);
      let pageLimit = useOptionPageLimit
        && Number.isInteger(requestedPageLimit) && requestedPageLimit >= 1
        ? requestedPageLimit : maxPages;

      const products = new Map();
      const warnings = [];
      let pageCount = 0;
      let orderCardsRead = 0;
      let unreadableCards = 0;
      let unreadableProducts = 0;
      let finishAtLimit = false;
      let abortedNextReason = null;
      let noYearFilters = false;
      let finalStatus = "complete";
      let finalStopReason = null;
      let categoriesStarted = false;
      let categoriesFinished = false;

      function productEntries() {
        return Array.from(products.values());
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
        const entries = productEntries();
        const resources = entries.map((entry) => {
          const resource = {
            key: `product:${entry.asin}`,
            type: entry.itemType || "other",
            name: entry.name,
            url: site.productUrl(entry.asin),
          };
          if (Array.isArray(entry.categories) && entry.categories.length) {
            resource.categories = [...entry.categories];
          }
          return resource;
        });
        const interactions = entries.map((entry) => ({
          resource: `product:${entry.asin}`,
          kind: "purchased",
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
          flow: "amazon.orders",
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
        if (products.size === 0) return null;
        if (finalStatus === "complete") {
          finalStatus = "partial";
          finalStopReason = "Stopped by user. Everything collected up to that point was kept.";
        }
        if (categoriesStarted && !categoriesFinished) {
          const message = "Category lookups were stopped before completion; collected items were kept.";
          if (!warnings.includes(message)) warnings.push(message);
        }
        return makeOutput();
      }

      async function enrichCategories() {
        if (!Number.isFinite(categoryLookupLimit) || categoryLookupLimit <= 0) return;
        const entries = productEntries();
        if (!entries.length) return;
        categoriesStarted = true;
        const lookupCount = Math.min(entries.length, categoryLookupLimit);
        ctx.log(
          `Reading Amazon categories for ${lookupCount} product `
          + `${lookupCount === 1 ? "page" : "pages"}.`,
        );
        let missed = 0;
        for (let index = 0; index < lookupCount; index += 1) {
          await ctx.checkpoint();
          const entry = entries[index];
          ctx.progress(
            `Reading Amazon categories ${index + 1}/${lookupCount}...`,
            { pagesVisited: pageCount, records: products.size },
          );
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
            + `${entries.length - lookupCount} older products were not enriched.`;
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

      ctx.setPartialOutputProvider(salvageOutput);

      async function readCurrentOrdersPage() {
        const snapshot = await ctx.evaluate(pageExtractOrders, []);
        if (!snapshot || !snapshot.present) {
          throw new Error("The Amazon orders page content could not be read.");
        }
        if (!snapshot.cards.length && !snapshot.hasNoOrders) {
          const message =
            "An Amazon orders page showed no order cards and no recognised empty-orders message; "
            + "it was treated as empty.";
          warnings.push(message);
          ctx.warn(message);
        }
        for (const card of snapshot.cards) {
          const date = parseAmazonOrderDate(card.dateText);
          const cardProducts = Array.isArray(card.products) ? card.products : [];
          const linkedAsins = Array.isArray(card.linkedAsins) ? card.linkedAsins : [];
          if (!date || !cardProducts.length) {
            unreadableCards += 1;
            continue;
          }
          const missingNames = Math.max(0, linkedAsins.length - cardProducts.length);
          unreadableProducts += missingNames;
          orderCardsRead += 1;
          for (const product of cardProducts) {
            const asin = String(product.asin || "").trim();
            if (!/^[A-Z0-9]{10}$/.test(asin)) {
              unreadableProducts += 1;
              continue;
            }
            const name = String(product.name || "").replace(/\s+/g, " ").trim().slice(0, 500);
            if (!name) {
              unreadableProducts += 1;
              continue;
            }
            let entry = products.get(asin);
            if (!entry) {
              entry = { asin, name, count: 0, first: null, last: null };
              products.set(asin, entry);
            }
            entry.count += 1;
            if (!entry.first || date < entry.first) entry.first = date;
            if (!entry.last || date > entry.last) entry.last = date;
          }
        }
        ctx.progress(
          `Read ${snapshot.cards.length} order ${snapshot.cards.length === 1 ? "card" : "cards"}`
          + ` (${products.size} ${products.size === 1 ? "product" : "products"}) on page ${pageCount}.`,
          { pagesVisited: pageCount, records: products.size },
        );
        return snapshot;
      }

      let yearFilters = [];
      let targetUrl = site.ordersUrl;
      let yearIndex = -1;
      let needNavigate = true;

      ctx.progress("Opening Amazon.co.uk orders in a visible working tab.");
      await ctx.openWorkingTab(site.ordersUrl);
      await ensureOrdersReady(ctx, site.ordersUrl);

      const rawFilters = await ctx.evaluate(pageReadOrderFilters, []);
      if (Array.isArray(rawFilters)) {
        for (const value of rawFilters) {
          if (typeof value === "string" && /^year-\d{4}$/.test(value) && !yearFilters.includes(value)) {
            yearFilters.push(value);
          }
        }
      }
      if (yearFilters.length) {
        yearIndex = 0;
        targetUrl = site.ordersFilterUrl(yearFilters[0]);
        needNavigate = true;
      } else {
        noYearFilters = true;
        targetUrl = site.ordersUrl;
        needNavigate = false;
      }

      try {
        while (true) {
          await ctx.checkpoint();
          if (needNavigate) {
            if (pageCount >= pageLimit) {
              const limitAction = await ctx.pause(
                "page_limit",
                `Reached the ${pageCount}-page limit with ${products.size} `
                + `${products.size === 1 ? "product" : "products"} from ${orderCardsRead} `
                + `${orderCardsRead === 1 ? "order card" : "order cards"} collected. Choose "Get `
                + `${ORDERS_PAGE_LIMIT_STEP} more pages" to continue in batches, "Get all remaining `
                + `pages" to read to the end automatically, or "Finish & export current selection" `
                + `to save what has been collected so far.`,
              );
              ctx.log(`Order page-limit choice: ${String(limitAction || "resume")}.`);
              if (limitAction === "finish") {
                finishAtLimit = true;
                break;
              }
              if (limitAction === "all") {
                pageLimit = Number.POSITIVE_INFINITY;
              } else {
                pageLimit += ORDERS_PAGE_LIMIT_STEP;
              }
            }
            await ctx.navigate(targetUrl);
            await ensureOrdersReady(ctx, targetUrl);
          }
          needNavigate = false;
          pageCount += 1;
          const snapshot = await readCurrentOrdersPage();

          if (snapshot.nextHref) {
            if (!site.isAllowedUrl(snapshot.nextHref)) {
              abortedNextReason =
                "Amazon showed a next-page link outside the allowed orders pages; "
                + "collected orders were kept.";
              warnings.push(abortedNextReason);
              ctx.warn(abortedNextReason);
              break;
            }
            targetUrl = snapshot.nextHref;
            needNavigate = true;
            continue;
          }

          if (yearFilters.length) {
            yearIndex += 1;
            if (yearIndex < yearFilters.length) {
              targetUrl = site.ordersFilterUrl(yearFilters[yearIndex]);
              needNavigate = true;
              continue;
            }
          }
          break;
        }
      } catch (error) {
        if (error?.name === "RunStopped" && products.size > 0) {
          const reason =
            `Stopped by user after reading ${pageCount} order ${pageCount === 1 ? "page" : "pages"}; `
            + `${products.size} ${products.size === 1 ? "product was" : "products were"} kept from `
            + `${orderCardsRead} ${orderCardsRead === 1 ? "order card" : "order cards"}.`;
          finalStatus = "partial";
          finalStopReason = reason;
          ctx.markPartial(reason);
          ctx.progress(
            `Stopped; kept ${products.size} ${products.size === 1 ? "product" : "products"} collected so far.`,
            { pagesVisited: pageCount, records: products.size },
          );
          return makeOutput();
        }
        throw error;
      }

      await enrichCategories();

      const reasons = [];
      if (finishAtLimit) {
        reasons.push(
          `Finished at the ${pageCount}-page limit; ${products.size} `
          + `${products.size === 1 ? "product" : "products"} and ${orderCardsRead} `
          + `${orderCardsRead === 1 ? "order card were" : "order cards were"} kept.`,
        );
      }
      if (unreadableCards > 0) {
        reasons.push(
          `${unreadableCards} order ${unreadableCards === 1 ? "card was" : "cards were"} skipped `
          + "because its order date or product links could not be read.",
        );
      }
      if (unreadableProducts > 0) {
        reasons.push(
          `${unreadableProducts} product ${unreadableProducts === 1 ? "link was" : "links were"} `
          + "skipped because its ASIN or title could not be read.",
        );
      }
      if (noYearFilters) {
        reasons.push(
          "No year filter was available; only the current default orders view was read, "
          + "so older orders may not be included.",
        );
      }
      if (abortedNextReason) reasons.push(abortedNextReason);
      finalStatus = reasons.length ? "partial" : "complete";
      finalStopReason = reasons.length ? reasons.join(" ") : null;
      if (finalStatus === "partial") ctx.markPartial(finalStopReason);

      ctx.progress(
        `Collected ${products.size} ${products.size === 1 ? "product" : "products"} from `
        + `${orderCardsRead} order ${orderCardsRead === 1 ? "card" : "cards"} across `
        + `${pageCount} order ${pageCount === 1 ? "page" : "pages"}.`,
        { pagesVisited: pageCount, records: products.size },
      );
      return makeOutput();
    },
  };
}

export const AMAZON_REAL_SITE = createAmazonSite("https://www.amazon.co.uk");
export const AMAZON_ORDERS_FLOW = makeAmazonOrdersFlow(AMAZON_REAL_SITE, {
  origins: ["https://www.amazon.co.uk/*"],
});
