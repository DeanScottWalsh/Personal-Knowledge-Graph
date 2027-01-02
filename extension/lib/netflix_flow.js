// Netflix viewing-history and ratings flow.
//
// The same flow logic is used with the real Netflix site and with a harmless
// local fixture site in the developer smoke test. Only the site adapter (origin,
// URLs, allowlist) differs. All page functions are self-contained because they
// are serialized into chrome.scripting.executeScript.

export const DEFAULT_PAGE_LIMIT = 100;
export const PAGE_LIMIT_STEP = 100;
export const DEFAULT_GENRE_LOOKUP_LIMIT = 30;

const SIGN_IN_MESSAGE =
  "Netflix is asking you to sign in. Sign in in the working tab, then click Resume.";
const PROFILE_SELECT_MESSAGE =
  "Choose the Netflix profile you want in the working tab, wait for its home page to load, then click Resume.";
const UNEXPECTED_ENTRY_MESSAGE =
  "Netflix did not show the expected home, sign-in or profile-selection page. Check the working tab, then click Resume.";
const UNEXPECTED_HISTORY_MESSAGE =
  "The working tab did not show the Netflix viewing history page. Check the tab, then click Resume.";

const ACTIVITY_LINK_SELECTOR = '[data-uia="profile-settings-page+preferences-card+activity"]';

function netflixPathAllowed(pathname) {
  const path = String(pathname || "").toLowerCase();
  if (path === "/" || path === "/browse" || path.startsWith("/browse/")) return true;
  if (path === "/account/profiles") return true;
  if (path.startsWith("/settings/")) return true;
  if (path.startsWith("/title/")) return true;
  if (path.startsWith("/login") || path.startsWith("/account/login") || path.startsWith("/signin")) return true;
  if (path.includes("profilesgate") || path.includes("whoiswatching")) return true;
  return false;
}

export function createNetflixSite(origin, { resourceOrigin = origin } = {}) {
  const base = String(origin || "").replace(/\/+$/, "");
  const resourceBase = String(resourceOrigin || origin).replace(/\/+$/, "");
  const parsed = new URL(base);
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("The Netflix site origin must use http or https.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("The Netflix site origin must not contain credentials.");
  }
  return {
    origin: parsed.origin,
    homeUrl: `${parsed.origin}/browse`,
    profilesUrl: `${parsed.origin}/account/profiles`,
    titleUrl(titleId) {
      return `${resourceBase}/title/${encodeURIComponent(titleId)}`;
    },
    titlePageUrl(titleId) {
      return `${parsed.origin}/title/${encodeURIComponent(titleId)}`;
    },
    isAllowedUrl(url) {
      try {
        const candidate = new URL(url);
        if (candidate.username || candidate.password) return false;
        return candidate.origin === parsed.origin && netflixPathAllowed(candidate.pathname);
      } catch {
        return false;
      }
    },
  };
}

export function parseNetflixHistoryDate(text) {
  const match = /^(\d{2})\/(\d{2})\/(\d{2})$/.exec(String(text || "").trim());
  if (!match) return null;
  const day = Number(match[1]);
  const month = Number(match[2]);
  const year = 2000 + Number(match[3]);
  const parsed = new Date(Date.UTC(year, month - 1, day));
  if (
    parsed.getUTCFullYear() !== year
    || parsed.getUTCMonth() !== month - 1
    || parsed.getUTCDate() !== day
  ) {
    return null;
  }
  return `${year}-${match[2]}-${match[1]}`;
}

// ---------------------------------------------------------------------------
// Self-contained page functions (serialized into the working tab)

function pageDetectEntry() {
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  const trigger = document.querySelector('[data-uia="navigation+profile-menu+trigger"]');
  const avatar = trigger && trigger.querySelector('img[data-uia="navigation+profile-menu+Avatar"]');
  if (trigger && avatar) return { kind: "browse" };
  return null;
}

function pageReadActiveProfile() {
  const trigger = document.querySelector('[data-uia="navigation+profile-menu+trigger"]');
  const avatar = trigger && trigger.querySelector('img[data-uia="navigation+profile-menu+Avatar"]');
  const name = (avatar && avatar.getAttribute("alt") ? avatar.getAttribute("alt") : "").trim();
  return name || null;
}

function pageDetectProfilesPage() {
  const path = location.pathname.toLowerCase();
  const button = document.querySelector(
    'button[data-uia^="menu-card+account-profiles-page+profiles-menu-card+"]',
  );
  if (button) return { kind: "profiles" };
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && path !== "/account/profiles") return { kind: "other" };
  return null;
}

function pageClickProfile(profileName) {
  const buttons = Array.from(document.querySelectorAll(
    'button[data-uia^="menu-card+account-profiles-page+profiles-menu-card+"]',
  ));
  const target = buttons.find((button) => button.getAttribute("aria-label") === profileName)
    || buttons.find((button) => (button.getAttribute("data-uia") || "").endsWith("+" + profileName));
  if (!target) return false;
  target.click();
  return true;
}

function pageDetectSettingsPage() {
  const link = document.querySelector('[data-uia="profile-settings-page+preferences-card+activity"]');
  if (link) return { kind: "settings" };
  const path = location.pathname.toLowerCase();
  const onSettingsPath = path.startsWith("/settings/")
    && !path.startsWith("/settings/viewed/") && !path.startsWith("/settings/rated/");
  if (
    onSettingsPath && document.readyState === "complete"
    && document.querySelector('[data-uia="profile-settings-page"]')
  ) {
    return { kind: "settings" };
  }
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && !onSettingsPath && path !== "/account/profiles") {
    return { kind: "other" };
  }
  return null;
}

function pageDetectHistoryPage() {
  if (document.querySelector('[data-uia="viewing-activity-page+page"]')) return { kind: "history" };
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && !path.startsWith("/settings/viewed/")) {
    return { kind: "other" };
  }
  return null;
}

function pageHistoryUpdate(previousRowCount) {
  const root = document.querySelector('[data-uia="viewing-activity-page+page"]');
  if (root) {
    const count = document.querySelectorAll(
      '[data-uia="viewing-activity-page+list-item"]',
    ).length;
    const more = document.querySelector(
      '[data-uia="viewing-activity-page+show-more-btn"]',
    );
    // A click can briefly hide/disable the control while the next page loads,
    // so only a row count increase or the control leaving the DOM counts as done.
    if (count > previousRowCount || !more) return { kind: "history" };
    return null;
  }
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && !path.startsWith("/settings/viewed/")) {
    return { kind: "other" };
  }
  return null;
}

function pageExtractHistory() {
  const root = document.querySelector('[data-uia="viewing-activity-page+page"]');
  if (!root) {
    return { present: false, rows: [], hasMore: false, watchedSelected: null, totalRows: 0 };
  }
  const rows = Array.from(document.querySelectorAll(
    '[data-uia="viewing-activity-page+list-item"]',
  )).map((row) => {
    const description = (
      row.querySelector('[data-uia="viewing-activity-page+list-item+description"]')?.textContent
      || ""
    ).trim();
    const link = row.querySelector(
      '[data-uia="viewing-activity-page+list-item+description+title-link"]',
    );
    const href = link?.href || link?.getAttribute("href") || "";
    const match = String(href).match(/\/title\/([A-Za-z0-9]+)/);
    const title = (link?.textContent || "").trim();
    // Netflix's textContent has the date immediately followed by the title
    // (no whitespace: "31/12/26Some Title"), so a trailing \b would fail here.
    const dateMatch = description.match(/^(\d{2}\/\d{2}\/\d{2})(?!\d)/);
    return {
      titleId: match ? match[1] : null,
      title,
      dateText: dateMatch ? dateMatch[1] : null,
    };
  });
  const moreButton = document.querySelector('[data-uia="viewing-activity-page+show-more-btn"]');
  let hasMore = false;
  if (moreButton) {
    const rect = moreButton.getBoundingClientRect();
    hasMore = !moreButton.disabled && rect.width > 0 && rect.height > 0;
  }
  const watchedTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
    (tab) => (tab.textContent || "").trim() === "Watched",
  );
  return {
    present: true,
    rows,
    hasMore,
    watchedSelected: watchedTab ? watchedTab.getAttribute("aria-selected") === "true" : null,
    totalRows: rows.length,
  };
}

function pageHistoryHasRows() {
  const root = document.querySelector('[data-uia="viewing-activity-page+page"]');
  if (!root) return false;
  return document.querySelectorAll('[data-uia="viewing-activity-page+list-item"]').length > 0;
}

function pageTitleGenreState() {
  const containers = Array.from(document.querySelectorAll(
    '[data-uia="previewModal--tags-genre"]',
  ));
  for (const container of containers) {
    const rect = container.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const text = String(container.innerText || container.textContent || "").trim();
    if (!/^Genres:/i.test(text)) continue;
    if (container.querySelector('a[href*="/browse/genre/"]')) return { kind: "genres" };
  }
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  return null;
}

function pageExtractTitleGenres() {
  const genres = [];
  const containers = Array.from(document.querySelectorAll(
    '[data-uia="previewModal--tags-genre"]',
  ));
  for (const container of containers) {
    const rect = container.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    const text = String(container.innerText || container.textContent || "").trim();
    if (!/^Genres:/i.test(text)) continue;
    for (const link of container.querySelectorAll('a[href*="/browse/genre/"]')) {
      const name = String(link.textContent || "").replace(/^[,\s]+|[,\s]+$/g, "").trim();
      if (name && !genres.includes(name)) genres.push(name);
    }
  }
  return genres;
}

function pageDetectRatingsPage() {
  if (document.querySelector('[data-uia="rating-history-page+page"]')) return { kind: "ratings" };
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && !path.startsWith("/settings/rated/")) {
    return { kind: "other" };
  }
  return null;
}

function pageRatingsHasRows() {
  const root = document.querySelector('[data-uia="rating-history-page+page"]');
  if (!root) return false;
  return document.querySelectorAll('[data-uia="rating-history-page+list-item"]').length > 0;
}

function pageRatingsUpdate(previousRowCount) {
  const root = document.querySelector('[data-uia="rating-history-page+page"]');
  if (root) {
    const count = document.querySelectorAll(
      '[data-uia="rating-history-page+list-item"]',
    ).length;
    const more = document.querySelector('[data-uia="rating-history-page+show-more-btn"]');
    if (count > previousRowCount || !more) return { kind: "ratings" };
    return null;
  }
  const path = location.pathname.toLowerCase();
  const passwordField = document.querySelector(
    'input[type="password"], input[name="password"], input[name="userLoginId"]',
  );
  if (
    path.startsWith("/login") || path.startsWith("/account/login")
    || path.startsWith("/signin") || Boolean(passwordField)
  ) {
    return { kind: "sign_in" };
  }
  if (
    path.includes("profilesgate") || path.includes("whoiswatching")
    || Boolean(document.querySelector('[data-uia*="profile-gate"], [data-uia*="profiles-gate"]'))
  ) {
    return { kind: "profile_select" };
  }
  if (document.readyState === "complete" && !path.startsWith("/settings/rated/")) {
    return { kind: "other" };
  }
  return null;
}

function pageExtractRatings() {
  const root = document.querySelector('[data-uia="rating-history-page+page"]');
  if (!root) {
    return { present: false, rows: [], hasMore: false, totalRows: 0 };
  }
  const rows = Array.from(document.querySelectorAll(
    '[data-uia="rating-history-page+list-item"]',
  )).map((row) => {
    const description = (
      row.querySelector('[data-uia="rating-history-page+list-item+description"]')?.textContent
      || ""
    ).trim();
    const link = row.querySelector(
      '[data-uia="rating-history-page+list-item+description+title-link"]',
    );
    const href = link?.href || link?.getAttribute("href") || "";
    const match = String(href).match(/\/title\/([A-Za-z0-9]+)/);
    const title = (link?.textContent || "").trim();
    const dateMatch = description.match(/^(\d{2}\/\d{2}\/\d{2})(?!\d)/);
    const selectedRatings = [];
    const candidates = [];
    const buttons = Array.from(row.querySelectorAll(
      'button[data-uia^="rating-history-page+list-item+"]',
    ));
    for (const button of buttons) {
      const uia = button.getAttribute("data-uia") || "";
      let rating = null;
      if (uia.endsWith("thumbs-down-btn")) rating = "thumbsDown";
      else if (uia.endsWith("thumbs-up-btn")) rating = "thumbsUp";
      else if (uia.endsWith("thumbs-way-up-btn")) rating = "twoThumbsUp";
      if (!rating) continue;
      const chip = button.querySelector("span") || button;
      const style = getComputedStyle(chip);
      candidates.push({ rating, style });
    }
    // Netflix has no aria-pressed on these buttons. In the rendered page the
    // selected chip has a non-transparent background (black in the observed
    // light theme) while the other two chips have a transparent background.
    const isOpaque = (value) => Boolean(
      value && value !== "transparent"
      && value !== "rgba(0, 0, 0, 0)" && value !== "rgb(0 0 0 / 0)"
      && !/^rgba\([^)]*,\s*0(?:\.0+)?\)$/.test(value)
    );
    for (const candidate of candidates) {
      if (isOpaque(candidate.style.backgroundColor)) selectedRatings.push(candidate.rating);
    }
    // Fallback for a theme/build that marks selection only by icon colour:
    // a single chip whose icon colour differs from the other two is selected.
    if (selectedRatings.length === 0 && candidates.length >= 2) {
      const colors = candidates.map((candidate) => candidate.style.color);
      const counts = new Map();
      for (const color of colors) counts.set(color, (counts.get(color) || 0) + 1);
      const uniqueColor = colors.find((color) => counts.get(color) === 1);
      if (uniqueColor && counts.size === 2) {
        for (const candidate of candidates) {
          if (candidate.style.color === uniqueColor) selectedRatings.push(candidate.rating);
        }
      }
    }
    return {
      titleId: match ? match[1] : null,
      title,
      dateText: dateMatch ? dateMatch[1] : null,
      rating: selectedRatings.length === 1 ? selectedRatings[0] : null,
    };
  });
  const moreButton = document.querySelector('[data-uia="rating-history-page+show-more-btn"]');
  let hasMore = false;
  if (moreButton) {
    const rect = moreButton.getBoundingClientRect();
    hasMore = !moreButton.disabled && rect.width > 0 && rect.height > 0;
  }
  return { present: true, rows, hasMore, totalRows: rows.length };
}

function pageClickRatingsShowMore() {
  const moreButton = document.querySelector('[data-uia="rating-history-page+show-more-btn"]');
  if (!moreButton || moreButton.disabled) return false;
  const rect = moreButton.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  moreButton.click();
  return true;
}

function pageClickShowMore() {
  const moreButton = document.querySelector(
    '[data-uia="viewing-activity-page+show-more-btn"]',
  );
  if (!moreButton || moreButton.disabled) return false;
  const rect = moreButton.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  moreButton.click();
  return true;
}

function pageClickWatchedTab() {
  const watchedTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
    (tab) => (tab.textContent || "").trim() === "Watched",
  );
  if (!watchedTab) return false;
  if (watchedTab.getAttribute("aria-selected") !== "true") watchedTab.click();
  return true;
}

function pageWatchedSelected() {
  const watchedTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
    (tab) => (tab.textContent || "").trim() === "Watched",
  );
  return Boolean(watchedTab && watchedTab.getAttribute("aria-selected") === "true");
}

function pageClickRatedTab() {
  const ratedTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
    (tab) => (tab.textContent || "").trim() === "Rated",
  );
  if (!ratedTab) return false;
  if (ratedTab.getAttribute("aria-selected") !== "true") ratedTab.click();
  return true;
}

function pageRatedSelected() {
  const ratedTab = Array.from(document.querySelectorAll('[role="tab"]')).find(
    (tab) => (tab.textContent || "").trim() === "Rated",
  );
  return Boolean(ratedTab && ratedTab.getAttribute("aria-selected") === "true");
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

async function readActiveProfileName(ctx) {
  try {
    return await ctx.waitFor(pageReadActiveProfile, [], {
      timeoutMs: 8000,
      intervalMs: 200,
      description: "the active Netflix profile name",
    });
  } catch (error) {
    if (error?.name === "PageTimeout") return "";
    throw error;
  }
}

async function confirmProfile(ctx) {
  for (let attempt = 0; attempt < 10; attempt += 1) {
    await ctx.checkpoint();
    const name = await readActiveProfileName(ctx);
    if (!name) return null;
    await ctx.pause(
      "confirm_profile",
      `Active Netflix profile: "${name}". Confirm this is the profile you want to import, then click Resume to read only this profile's viewing history and ratings. Click Stop to cancel.`,
    );
    const after = await readActiveProfileName(ctx);
    if (after && after === name) return name;
  }
  return null;
}

async function ensureHistoryReady(ctx, historyUrl) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await ctx.checkpoint();
    await ctx.guardCurrentUrl();
    const state = await recognized(ctx, pageDetectHistoryPage, [], "the Netflix viewing history page");
    if (state && state.kind === "history") return;
    if (state && state.kind === "sign_in") {
      await ctx.pause("sign_in", SIGN_IN_MESSAGE);
      await ctx.navigate(historyUrl);
      continue;
    }
    if (state && state.kind === "profile_select") {
      await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
      await ctx.navigate(historyUrl);
      continue;
    }
    await ctx.pause("unexpected", UNEXPECTED_HISTORY_MESSAGE);
  }
  throw new Error("Netflix viewing history did not become available.");
}

async function ensureWatchedSelected(ctx) {
  const tabSelected = await ctx.evaluate(pageWatchedSelected, []);
  if (tabSelected) return;
  const clicked = await ctx.evaluate(pageClickWatchedTab, []);
  if (!clicked) return;
  await ctx.waitFor(pageWatchedSelected, [], {
    timeoutMs: 10000,
    intervalMs: 200,
    description: "the Netflix Watched tab",
  });
}

async function ensureRatedSelected(ctx) {
  const tabSelected = await ctx.evaluate(pageRatedSelected, []);
  if (tabSelected) return;
  const clicked = await ctx.evaluate(pageClickRatedTab, []);
  if (!clicked) return;
  await ctx.waitFor(pageRatedSelected, [], {
    timeoutMs: 10000,
    intervalMs: 200,
    description: "the Netflix Rated tab",
  });
}

async function waitForHistoryContent(ctx) {
  try {
    await ctx.waitFor(pageHistoryHasRows, [], {
      timeoutMs: 15000,
      intervalMs: 200,
      description: "Netflix viewing-history rows to load",
    });
    return true;
  } catch (error) {
    if (error?.name === "PageTimeout") return false;
    throw error;
  }
}

async function readGenresForTitle(ctx, titleUrl) {
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      await ctx.navigate(titleUrl);
    } catch (error) {
      if (error?.name === "PageTimeout") return null;
      throw error;
    }
    let state;
    try {
      state = await ctx.waitFor(pageTitleGenreState, [], {
        timeoutMs: 10000,
        intervalMs: 250,
        description: "Netflix title genres",
      });
    } catch (error) {
      if (error?.name === "PageTimeout") return null;
      throw error;
    }
    if (state && state.kind === "genres") {
      await ctx.sleep(250);
      const genres = await ctx.evaluate(pageExtractTitleGenres, []);
      return Array.isArray(genres) ? genres.slice(0, 12) : [];
    }
    if (state && state.kind === "sign_in") {
      await ctx.pause("sign_in", SIGN_IN_MESSAGE);
      continue;
    }
    if (state && state.kind === "profile_select") {
      await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
      continue;
    }
    return null;
  }
  return null;
}

async function ensureRatingsReady(ctx, ratedUrl) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await ctx.checkpoint();
    await ctx.guardCurrentUrl();
    const state = await recognized(ctx, pageDetectRatingsPage, [], "the Netflix ratings page");
    if (state && state.kind === "ratings") return;
    if (state && state.kind === "sign_in") {
      await ctx.pause("sign_in", SIGN_IN_MESSAGE);
      await ctx.navigate(ratedUrl);
      continue;
    }
    if (state && state.kind === "profile_select") {
      await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
      await ctx.navigate(ratedUrl);
      continue;
    }
    await ctx.pause(
      "unexpected",
      "The working tab did not show the Netflix ratings page. Check the tab, then click Resume.",
    );
  }
  throw new Error("Netflix ratings page did not become available.");
}

async function waitForRatingsContent(ctx) {
  try {
    await ctx.waitFor(pageRatingsHasRows, [], {
      timeoutMs: 15000,
      intervalMs: 200,
      description: "Netflix ratings rows to load",
    });
    return true;
  } catch (error) {
    if (error?.name === "PageTimeout") return false;
    throw error;
  }
}

export function makeNetflixViewingHistoryFlow(site, {
  id = "netflix.viewing_history",
  batchFlow = "netflix.viewing_history",
  source = "netflix",
  label = "Netflix history & ratings",
  buttonLabel = "Netflix history & ratings",
  description = "Reads the viewing history and ratings of the Netflix profile you confirm, plus genres for recent titles. Pauses for sign-in, profile selection and confirmation; does not change Netflix settings.",
  origins = [],
  maxPages = DEFAULT_PAGE_LIMIT,
  useOptionPageLimit = false,
  genreLookupLimit = DEFAULT_GENRE_LOOKUP_LIMIT,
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

      let historyUrl = null;
      let profileName = null;

      ctx.progress("Opening Netflix in a visible working tab.");
      await ctx.openWorkingTab(site.homeUrl);

      // Entry and profile selection. The user chooses the profile normally in
      // Netflix; this flow only clicks the already-active profile's settings
      // entry after the user confirms the active name.
      while (!historyUrl) {
        await ctx.navigate(site.homeUrl);
        const entry = await recognized(ctx, pageDetectEntry, [], "the Netflix home page");
        if (!entry) {
          await ctx.pause("unexpected", UNEXPECTED_ENTRY_MESSAGE);
          continue;
        }
        if (entry.kind === "sign_in") {
          await ctx.pause("sign_in", SIGN_IN_MESSAGE);
          continue;
        }
        if (entry.kind === "profile_select") {
          await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
          continue;
        }

        const confirmed = await confirmProfile(ctx);
        if (!confirmed) continue;
        ctx.progress(`Opening viewing history and ratings for profile "${confirmed}".`);

        await ctx.navigate(site.profilesUrl);
        const profilesState = await recognized(ctx, pageDetectProfilesPage, [], "the Netflix profiles page");
        if (!profilesState) {
          await ctx.pause("unexpected", "Netflix did not show the profiles page. Check the working tab, then click Resume.");
          continue;
        }
        if (profilesState.kind === "sign_in") {
          await ctx.pause("sign_in", SIGN_IN_MESSAGE);
          continue;
        }
        if (profilesState.kind === "profile_select") {
          await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
          continue;
        }
        if (profilesState.kind !== "profiles") {
          await ctx.pause("unexpected", "Netflix did not show the profiles page. Check the working tab, then click Resume.");
          continue;
        }

        const clickedProfile = await ctx.evaluate(pageClickProfile, [confirmed]);
        if (!clickedProfile) {
          throw new Error(
            `The confirmed profile "${confirmed}" was not found on the Netflix profiles page.`,
          );
        }
        const settingsState = await recognized(ctx, pageDetectSettingsPage, [], "the Netflix profile settings page");
        if (!settingsState) {
          await ctx.pause("unexpected", "Netflix did not show the profile settings page. Check the working tab, then click Resume.");
          continue;
        }
        if (settingsState.kind === "sign_in") {
          await ctx.pause("sign_in", SIGN_IN_MESSAGE);
          continue;
        }
        if (settingsState.kind === "profile_select") {
          await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
          continue;
        }
        if (settingsState.kind !== "settings") {
          await ctx.pause("unexpected", "Netflix did not show the profile settings page. Check the working tab, then click Resume.");
          continue;
        }

        await ctx.waitForSelector(ACTIVITY_LINK_SELECTOR, {
          timeoutMs: 15000,
          intervalMs: 200,
          description: "the Netflix Watch history link",
        });
        await ctx.guardCurrentUrl();
        await ctx.followLink(ACTIVITY_LINK_SELECTOR);

        const historyState = await recognized(ctx, pageDetectHistoryPage, [], "the Netflix viewing history page");
        if (historyState && historyState.kind === "history") {
          historyUrl = await ctx.currentUrl();
          profileName = confirmed;
          break;
        }
        if (historyState && historyState.kind === "sign_in") {
          await ctx.pause("sign_in", SIGN_IN_MESSAGE);
          continue;
        }
        if (historyState && historyState.kind === "profile_select") {
          await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
          continue;
        }
        await ctx.pause("unexpected", UNEXPECTED_HISTORY_MESSAGE);
      }

      const historyWarnings = [];
      const ratingWarnings = [];
      const genreWarnings = [];
      let emptyNoticeGiven = false;
      async function prepareHistoryPage() {
        await ensureHistoryReady(ctx, historyUrl);
        await ensureWatchedSelected(ctx);
        const loaded = await waitForHistoryContent(ctx);
        if (!loaded && !emptyNoticeGiven) {
          emptyNoticeGiven = true;
          const message = "No viewing-history rows appeared within 15 seconds; the profile's history was treated as empty.";
          historyWarnings.push(message);
          ctx.warn(message);
        }
        return loaded;
      }

      let historyLoaded = await prepareHistoryPage();

      const rowsByTitle = new Map();
      const signatures = new Set();
      const ratedTitleIds = new Set();
      let unreadableRows = 0;
      let unreadableRatings = 0;
      let pageCount = 1;
      let ratingPageCount = 0;
      let ratingsStarted = false;
      let ratingsFinished = false;
      let ratingEmptyNoticeGiven = false;
      let finalHistoryStatus = "complete";
      let finalHistoryStopReason = null;
      let finalRatingsStatus = "skipped";
      let finalRatingsStopReason = "Run finished during viewing history.";

      function historyEntries() {
        return Array.from(rowsByTitle.values()).filter((entry) => entry.count > 0);
      }

      function ratingEntries() {
        return Array.from(ratedTitleIds)
          .map((titleId) => rowsByTitle.get(titleId))
          .filter((entry) => entry && entry.rating);
      }

      async function readCurrentRows() {
        const snapshot = await ctx.evaluate(pageExtractHistory, []);
        if (!snapshot.present) return snapshot;
        for (const row of snapshot.rows) {
          if (!row.titleId || !row.title) {
            unreadableRows += 1;
            continue;
          }
          const date = parseNetflixHistoryDate(row.dateText);
          if (!date) {
            unreadableRows += 1;
            continue;
          }
          const signature = `${row.titleId}|${date}`;
          if (signatures.has(signature)) continue;
          signatures.add(signature);
          const existing = rowsByTitle.get(row.titleId);
          if (!existing) {
            rowsByTitle.set(row.titleId, {
              titleId: row.titleId,
              title: row.title,
              count: 1,
              first: date,
              last: date,
            });
          } else {
            existing.count += 1;
            if (date < existing.first) existing.first = date;
            if (date > existing.last) existing.last = date;
          }
        }
        ctx.progress(
          `Read ${signatures.size} viewing-history ${signatures.size === 1 ? "entry" : "entries"} `
          + `(${historyEntries().length} ${historyEntries().length === 1 ? "title" : "titles"}).`,
          { pagesVisited: pageCount, records: historyEntries().length },
        );
        return snapshot;
      }

      function resourceFor(entry) {
        const resource = {
          key: `title:${entry.titleId}`,
          type: "video",
          name: entry.title,
          url: site.titleUrl(entry.titleId),
        };
        if (Array.isArray(entry.genres) && entry.genres.length) {
          resource.genres = [...entry.genres];
        }
        return resource;
      }

      function dateRangeFor(entries, kind) {
        const dates = [];
        for (const entry of entries) {
          if (kind === "history") {
            if (entry.first) dates.push(entry.first);
            if (entry.last) dates.push(entry.last);
          } else if (entry.ratingDate) {
            dates.push(entry.ratingDate);
          }
        }
        dates.sort();
        return dates.length ? { first: dates[0], last: dates[dates.length - 1] } : null;
      }

      function partWarnings(baseWarnings, status, stopReason) {
        const result = [];
        for (const warning of baseWarnings) {
          if (warning && !result.includes(warning)) result.push(warning);
        }
        if ((status === "partial" || status === "failed") && stopReason && !result.includes(stopReason)) {
          result.push(stopReason);
        }
        return result;
      }

      function makeOutput() {
        const histEntries = historyEntries();
        const rateEntries = ratingEntries();
        const ratingsHaveRecords = !["skipped", "failed"].includes(finalRatingsStatus);
        const historyResources = histEntries.map(resourceFor);
        const historyInteractions = histEntries.map((entry) => ({
          resource: `title:${entry.titleId}`,
          kind: "watched",
          count: entry.count,
          first: entry.first,
          last: entry.last,
        }));
        const ratingResources = ratingsHaveRecords ? rateEntries.map(resourceFor) : [];
        const ratingInteractions = ratingsHaveRecords
          ? rateEntries.map((entry) => {
            const interaction = {
              resource: `title:${entry.titleId}`,
              kind: "rated",
              rating: entry.rating,
            };
            if (entry.ratingDate) interaction.date = entry.ratingDate;
            return interaction;
          })
          : [];
        return {
          context: { profile: profileName },
          parts: [
            {
              flow: "netflix.viewing_history",
              status: finalHistoryStatus,
              stopReason: finalHistoryStatus === "complete" ? null : finalHistoryStopReason,
              warnings: partWarnings(historyWarnings, finalHistoryStatus, finalHistoryStopReason),
              dateRange: dateRangeFor(histEntries, "history"),
              resources: historyResources,
              interactions: historyInteractions,
              memberships: [],
            },
            {
              flow: "netflix.ratings",
              status: finalRatingsStatus,
              stopReason: finalRatingsStatus === "complete" ? null : finalRatingsStopReason,
              warnings: partWarnings(ratingWarnings, finalRatingsStatus, finalRatingsStopReason),
              dateRange: ratingsHaveRecords ? dateRangeFor(rateEntries, "ratings") : null,
              resources: ratingResources,
              interactions: ratingInteractions,
              memberships: [],
            },
          ],
        };
      }

      let genresStarted = false;
      let genresFinished = false;
      async function enrichGenres() {
        if (!Number.isFinite(genreLookupLimit) || genreLookupLimit <= 0) return;
        genresStarted = true;
        const groups = new Map();
        for (const entry of rowsByTitle.values()) {
          const seriesMatch = entry.title.match(/^(.+?): (?:Season \d+|Limited Series|Part \d+):/i);
          const groupKey = seriesMatch
            ? `series:${seriesMatch[1].trim().toLowerCase()}` : `title:${entry.titleId}`;
          if (!groups.has(groupKey)) {
            groups.set(groupKey, { titleId: entry.titleId, entries: [] });
          }
          groups.get(groupKey).entries.push(entry);
        }
        const groupList = Array.from(groups.values());
        const lookupCount = Math.min(groupList.length, genreLookupLimit);
        if (lookupCount <= 0) {
          genresFinished = true;
          return;
        }
        ctx.log(
          `Reading Netflix genres for ${lookupCount} title `
          + `${lookupCount === 1 ? "group" : "groups"} from their title pages.`,
        );
        let missed = 0;
        for (let index = 0; index < lookupCount; index += 1) {
          await ctx.checkpoint();
          const group = groupList[index];
          ctx.progress(
            `Reading Netflix genres ${index + 1}/${lookupCount}...`,
            { pagesVisited: pageCount + ratingPageCount, records: rowsByTitle.size },
          );
          const genres = await readGenresForTitle(ctx, site.titlePageUrl(group.titleId));
          if (Array.isArray(genres) && genres.length) {
            for (const entry of group.entries) entry.genres = [...genres];
          } else {
            missed += 1;
          }
          await ctx.sleep(150);
        }
        if (groupList.length > lookupCount) {
          const message = `Genres were read for the ${lookupCount} most recent title groups; `
            + `${groupList.length - lookupCount} older groups were not enriched.`;
          genreWarnings.push(message);
          ctx.warn(message);
        }
        if (missed > 0) {
          const message = `Genres could not be read for ${missed} of ${lookupCount} title lookups.`;
          genreWarnings.push(message);
          ctx.warn(message);
        }
        genresFinished = true;
      }

      function salvageOutput() {
        if (signatures.size === 0 && ratedTitleIds.size === 0) return null;
        if (!ratingsStarted) {
          if (finalHistoryStatus === "complete") {
            finalHistoryStatus = "partial";
            finalHistoryStopReason = "Stopped by user. Everything collected up to that point was kept.";
          }
          finalRatingsStatus = "skipped";
          finalRatingsStopReason = "Run stopped during viewing history.";
        } else if (!ratingsFinished) {
          finalRatingsStatus = "partial";
          finalRatingsStopReason = "Stopped by user. Ratings collected up to that point were kept.";
        }
        if (genresStarted && !genresFinished) {
          const message = "Genre lookups were stopped before completion; collected data was kept.";
          if (!historyWarnings.includes(message)) historyWarnings.push(message);
        }
        return makeOutput();
      }

      async function prepareRatingsPage(ratedUrl) {
        await ensureRatingsReady(ctx, ratedUrl);
        await ensureRatedSelected(ctx);
        const loaded = await waitForRatingsContent(ctx);
        if (!loaded && !ratingEmptyNoticeGiven) {
          ratingEmptyNoticeGiven = true;
          const message = "No ratings rows appeared within 15 seconds; the profile's ratings were treated as empty.";
          ratingWarnings.push(message);
          ctx.warn(message);
        }
        return loaded;
      }

      async function readRatingsRows() {
        const snapshot = await ctx.evaluate(pageExtractRatings, []);
        if (!snapshot.present) return snapshot;
        for (const row of snapshot.rows) {
          if (!row.titleId || !row.title || !row.rating) {
            unreadableRatings += 1;
            continue;
          }
          let ratingDate = null;
          if (row.dateText) {
            ratingDate = parseNetflixHistoryDate(row.dateText);
            if (!ratingDate) {
              unreadableRatings += 1;
              continue;
            }
          }
          let entry = rowsByTitle.get(row.titleId);
          if (!entry) {
            entry = { titleId: row.titleId, title: row.title, count: 0, first: null, last: null };
            rowsByTitle.set(row.titleId, entry);
          }
          if (ratedTitleIds.has(row.titleId)) continue;
          entry.rating = row.rating;
          if (ratingDate) entry.ratingDate = ratingDate;
          ratedTitleIds.add(row.titleId);
        }
        ctx.progress(
          `Read ${ratedTitleIds.size} Netflix ${ratedTitleIds.size === 1 ? "rating" : "ratings"}.`,
          { pagesVisited: pageCount + ratingPageCount, records: rowsByTitle.size },
        );
        return snapshot;
      }

      ctx.setPartialOutputProvider(salvageOutput);

      let finishAtLimit = false;
      let snapshot = await readCurrentRows();
      if (snapshot?.present && snapshot.totalRows > 0 && historyEntries().length === 0) {
        throw new Error(
          "Netflix showed viewing-history rows, but their date or title link could not be read. "
          + "The page format may have changed; no data was collected.",
        );
      }
      try {
        while (true) {
          await ctx.checkpoint();
          if (!snapshot || !snapshot.present) {
            historyLoaded = await prepareHistoryPage();
            snapshot = await readCurrentRows();
            continue;
          }
          if (!historyLoaded && snapshot.totalRows === 0) break;
          if (!snapshot.hasMore) {
            // Give a late "Show more" control a brief moment to render with the
            // final row batch before deciding this is the end of the history.
            await ctx.sleep(450);
            const recheck = await ctx.evaluate(pageExtractHistory, []);
            if (recheck.present && recheck.hasMore) {
              snapshot = recheck;
              continue;
            }
            if (recheck.present) snapshot = recheck;
            break;
          }
          if (pageCount >= pageLimit) {
            const limitAction = await ctx.pause(
              "page_limit",
              `Reached the ${pageCount}-page limit with ${historyEntries().length} `
              + `${historyEntries().length === 1 ? "title" : "titles"} and ${signatures.size} `
              + `${signatures.size === 1 ? "entry" : "entries"} collected. Choose "Get ${PAGE_LIMIT_STEP} `
              + `more pages" to continue in batches, "Get all remaining pages" to read to the end `
              + `automatically, or "Finish & export current selection" to save what has been collected so far.`,
            );
            ctx.log(`Page-limit choice: ${String(limitAction || "resume")}.`);
            if (limitAction === "finish") {
              finishAtLimit = true;
              break;
            }
            if (limitAction === "all") {
              pageLimit = Number.POSITIVE_INFINITY;
            } else {
              pageLimit += PAGE_LIMIT_STEP;
            }
            continue;
          }

          const previousRowCount = snapshot.totalRows;
          const clicked = await ctx.evaluate(pageClickShowMore, []);
          if (!clicked) {
            throw new Error("Netflix showed a 'Show more' control that could not be used.");
          }
          let update;
          try {
            update = await ctx.waitFor(pageHistoryUpdate, [previousRowCount], {
              timeoutMs: 25000,
              intervalMs: 300,
              description: "additional Netflix viewing history",
            });
          } catch (error) {
            if (error?.name === "PageTimeout") {
              const latest = await ctx.evaluate(pageExtractHistory, []);
              if (latest.present && !latest.hasMore && latest.totalRows === previousRowCount) {
                const message = "Show more did not add entries and its control is no longer available; the viewing history ended there.";
                historyWarnings.push(message);
                ctx.warn(message);
                break;
              }
              throw new Error("Timed out waiting for Netflix to show more viewing history.");
            }
            throw error;
          }

          if (update && update.kind === "history") {
            pageCount += 1;
            await readCurrentRows();
            await ctx.sleep(300);
            snapshot = await ctx.evaluate(pageExtractHistory, []);
            continue;
          }

          if (update && update.kind === "sign_in") {
            await ctx.pause("sign_in", SIGN_IN_MESSAGE);
          } else if (update && update.kind === "profile_select") {
            await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
          } else {
            await ctx.pause(
              "unexpected",
              "The working tab left the Netflix viewing history page. Check the tab, then click Resume to return to the profile's history.",
            );
          }
          await ctx.navigate(historyUrl);
          historyLoaded = await prepareHistoryPage();
          pageCount += 1;
          await readCurrentRows();
          snapshot = await ctx.evaluate(pageExtractHistory, []);
        }
      } catch (error) {
        if (error?.name === "RunStopped" && signatures.size > 0) {
          const reason = `Stopped by user after reading ${pageCount} history ${pageCount === 1 ? "page" : "pages"}; `
            + `${historyEntries().length} ${historyEntries().length === 1 ? "title" : "titles"} and ${signatures.size} `
            + `${signatures.size === 1 ? "entry was" : "entries were"} kept.`;
          finalHistoryStatus = "partial";
          finalHistoryStopReason = reason;
          finalRatingsStatus = "skipped";
          finalRatingsStopReason = "Run stopped during viewing history.";
          ctx.markPartial(reason);
          ctx.progress(
            `Stopped; kept ${historyEntries().length} ${historyEntries().length === 1 ? "title" : "titles"} collected so far.`,
            { pagesVisited: pageCount, records: historyEntries().length },
          );
          return makeOutput();
        }
        throw error;
      }

      const historyReasons = [];
      if (finishAtLimit) {
        historyReasons.push(
          `Finished at the ${pageCount}-page limit; ${historyEntries().length} `
          + `${historyEntries().length === 1 ? "title" : "titles"} and ${signatures.size} `
          + `${signatures.size === 1 ? "entry were" : "entries were"} kept.`,
        );
      }
      if (unreadableRows > 0) {
        historyReasons.push(
          `${unreadableRows} viewing-history ${unreadableRows === 1 ? "row was" : "rows were"} `
          + "skipped because its title link or date could not be read.",
        );
      }
      finalHistoryStatus = historyReasons.length ? "partial" : "complete";
      finalHistoryStopReason = historyReasons.length ? historyReasons.join(" ") : null;

      if (finishAtLimit) {
        finalRatingsStatus = "skipped";
        finalRatingsStopReason = "Finished during viewing history at the page limit.";
      } else {
        ratingsStarted = true;
        const ratedUrl = historyUrl.replace("/settings/viewed/", "/settings/rated/");
        try {
          ratingPageCount = 1;
          await ctx.navigate(ratedUrl);
          let ratingsLoaded = await prepareRatingsPage(ratedUrl);
          let ratingSnapshot = await readRatingsRows();
          let ratingPageLimit = Number.isFinite(pageLimit) ? maxPages : Number.POSITIVE_INFINITY;
          let finishRatingsAtLimit = false;
          try {
            while (true) {
              await ctx.checkpoint();
              if (!ratingSnapshot || !ratingSnapshot.present) {
                ratingsLoaded = await prepareRatingsPage(ratedUrl);
                ratingSnapshot = await readRatingsRows();
                continue;
              }
              if (!ratingsLoaded && ratingSnapshot.totalRows === 0) break;
              if (!ratingSnapshot.hasMore) {
                await ctx.sleep(450);
                const recheck = await ctx.evaluate(pageExtractRatings, []);
                if (recheck.present && recheck.hasMore) {
                  ratingSnapshot = recheck;
                  continue;
                }
                if (recheck.present) ratingSnapshot = recheck;
                break;
              }
              if (ratingPageCount >= ratingPageLimit) {
                const limitAction = await ctx.pause(
                  "page_limit",
                  `Reached the ${ratingPageCount}-page ratings limit with ${ratedTitleIds.size} `
                  + `${ratedTitleIds.size === 1 ? "rating" : "ratings"} collected. Choose "Get ${PAGE_LIMIT_STEP} `
                  + `more pages" to continue in batches, "Get all remaining pages" to read to the end `
                  + `automatically, or "Finish & export current selection" to save the ratings collected so far.`,
                );
                ctx.log(`Ratings page-limit choice: ${String(limitAction || "resume")}.`);
                if (limitAction === "finish") {
                  finishRatingsAtLimit = true;
                  break;
                }
                if (limitAction === "all") {
                  ratingPageLimit = Number.POSITIVE_INFINITY;
                } else {
                  ratingPageLimit += PAGE_LIMIT_STEP;
                }
                continue;
              }
              const previousRowCount = ratingSnapshot.totalRows;
              const clicked = await ctx.evaluate(pageClickRatingsShowMore, []);
              if (!clicked) {
                throw new Error("Netflix showed a 'Show more' control on ratings that could not be used.");
              }
              let update;
              try {
                update = await ctx.waitFor(pageRatingsUpdate, [previousRowCount], {
                  timeoutMs: 25000,
                  intervalMs: 300,
                  description: "additional Netflix ratings",
                });
              } catch (error) {
                if (error?.name === "PageTimeout") {
                  const latest = await ctx.evaluate(pageExtractRatings, []);
                  if (latest.present && !latest.hasMore && latest.totalRows === previousRowCount) {
                    const message = "Ratings Show more did not add entries and its control is no longer available; the ratings list ended there.";
                    ratingWarnings.push(message);
                    ctx.warn(message);
                    break;
                  }
                  throw new Error("Timed out waiting for Netflix to show more ratings.");
                }
                throw error;
              }
              if (update && update.kind === "ratings") {
                ratingPageCount += 1;
                await readRatingsRows();
                await ctx.sleep(300);
                ratingSnapshot = await ctx.evaluate(pageExtractRatings, []);
                continue;
              }
              if (update && update.kind === "sign_in") {
                await ctx.pause("sign_in", SIGN_IN_MESSAGE);
              } else if (update && update.kind === "profile_select") {
                await ctx.pause("profile_select", PROFILE_SELECT_MESSAGE);
              } else {
                await ctx.pause(
                  "unexpected",
                  "The working tab left the Netflix ratings page. Check the tab, then click Resume to return to the profile's ratings.",
                );
              }
              await ctx.navigate(ratedUrl);
              ratingsLoaded = await prepareRatingsPage(ratedUrl);
              ratingPageCount += 1;
              await readRatingsRows();
              ratingSnapshot = await ctx.evaluate(pageExtractRatings, []);
            }
          } finally {
            const ratingReasons = [];
            if (finishRatingsAtLimit) {
              ratingReasons.push(
                `Finished at the ${ratingPageCount}-page ratings limit; ${ratedTitleIds.size} `
                + `${ratedTitleIds.size === 1 ? "rating was" : "ratings were"} kept.`,
              );
            }
            if (unreadableRatings > 0) {
              ratingReasons.push(
                `${unreadableRatings} rating ${unreadableRatings === 1 ? "row was" : "rows were"} `
                + "skipped because its rating, title link or date could not be read.",
              );
            }
            if (ratingReasons.length) {
              finalRatingsStatus = "partial";
              finalRatingsStopReason = ratingReasons.join(" ");
            } else {
              finalRatingsStatus = "complete";
              finalRatingsStopReason = null;
            }
            ratingsFinished = true;
          }
        } catch (error) {
          if (error?.name === "RunStopped" || error?.name === "WorkingTabClosed") throw error;
          const kept = ratedTitleIds.size;
          finalRatingsStatus = kept > 0 ? "partial" : "failed";
          finalRatingsStopReason = `Ratings could not be read completely: ${error?.message ? String(error.message) : String(error)}`;
          ratingWarnings.push(finalRatingsStopReason);
          ratingsFinished = true;
        }
      }

      await enrichGenres();
      historyWarnings.push(...genreWarnings);

      const overallReasons = [];
      if (finalHistoryStatus === "partial" || finalHistoryStatus === "failed") {
        if (finalHistoryStopReason) overallReasons.push(finalHistoryStopReason);
      }
      if (finalRatingsStatus === "partial" || finalRatingsStatus === "failed") {
        if (finalRatingsStopReason) overallReasons.push(`Ratings: ${finalRatingsStopReason}`);
      }
      if (overallReasons.length) ctx.markPartial(overallReasons.join(" "));

      const histCount = historyEntries().length;
      const ratingCount = ratingEntries().length;
      ctx.progress(
        `Collected ${histCount} ${histCount === 1 ? "title" : "titles"} of history and `
        + `${ratingCount} ${ratingCount === 1 ? "rating" : "ratings"} from profile "${profileName}".`,
        { pagesVisited: pageCount + ratingPageCount, records: rowsByTitle.size },
      );
      return makeOutput();
    },
  };
}

export const NETFLIX_REAL_SITE = createNetflixSite("https://www.netflix.com");
export const NETFLIX_VIEWING_HISTORY_FLOW = makeNetflixViewingHistoryFlow(NETFLIX_REAL_SITE, {
  origins: ["https://www.netflix.com/*"],
});
