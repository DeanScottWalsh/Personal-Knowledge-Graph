// Developer-only fixture flow for exercising the runner lifecycle without any
// account data. It is not a Phase 2 batch flow and is never submitted to the app.

export const DEFAULT_FIXTURE_BASE = "http://127.0.0.1:8765/fixture";

export function isAllowedFixtureUrl(url, options = {}) {
  try {
    const parsed = new URL(url);
    const base = new URL(options.fixtureBase || DEFAULT_FIXTURE_BASE);
    if (parsed.protocol !== "http:" || parsed.hostname !== "127.0.0.1") return false;
    if (base.protocol !== "http:" || base.hostname !== "127.0.0.1") return false;
    if (base.username || base.password) return false;
    if (parsed.origin !== base.origin) return false;
    const basePath = base.pathname.replace(/\/+$/, "");
    if (!basePath) return false;
    return parsed.pathname.startsWith(basePath + "/");
  } catch {
    return false;
  }
}

export const TEST_FLOW = {
  id: "test.fixture",
  label: "Test flow (no account data)",
  source: "fixture",
  description:
    "Opens harmless local test pages and exercises pause, resume, stop and coverage. "
    + "It does not visit Amazon or Netflix and does not send a batch to the app.",
  isAllowedUrl: isAllowedFixtureUrl,

  async run(ctx, options = {}) {
    const mode = ["manual", "unexpected", "blocked"].includes(options.fixtureMode)
      ? options.fixtureMode : "auto";
    const base = String(options.fixtureBase || DEFAULT_FIXTURE_BASE).replace(/\/+$/, "");
    const startPages = {
      auto: "start-auto.html",
      manual: "start-manual.html",
      unexpected: "start-unexpected.html",
      blocked: "start-blocked.html",
    };
    const startPage = startPages[mode];

    ctx.progress("Opening the harmless test page.");
    await ctx.openWorkingTab(`${base}/${startPage}`);

    const visited = new Set();
    for (let pass = 0; pass < 30; pass += 1) {
      await ctx.checkpoint();
      await ctx.guardCurrentUrl();
      await ctx.waitForSelector("[data-runner-page], [data-runner-complete]", {
        timeoutMs: 10000,
        description: "a test page marker",
      });

      const page = await ctx.evaluate(() => {
        const body = document.body;
        return {
          pageKind: body?.dataset?.runnerPage || "",
          state: body?.dataset?.runnerState || "",
          ready: body?.dataset?.runnerReady === "true",
          done: Boolean(document.querySelector("[data-runner-complete]")),
          hasNext: Boolean(document.querySelector("a[data-runner-next]")),
          path: location.pathname,
        };
      });

      if (page.path) visited.add(page.path);
      ctx.progress(`Read the ${page.pageKind || "test"} page.`, { pagesVisited: visited.size });

      if (page.state === "sign_in") {
        await ctx.pause(
          "sign_in",
          "The test page is showing a synthetic sign-in step. Use the page's Simulate sign-in button, then click Resume.",
        );
        continue;
      }
      if (page.state === "challenge") {
        await ctx.pause(
          "challenge",
          "The test page is showing a synthetic check. Complete it in the page, then click Resume.",
        );
        continue;
      }
      if (page.done) {
        ctx.progress("Test flow completed.", { pagesVisited: visited.size });
        return;
      }
      if (mode === "manual" && page.pageKind === "wait" && !page.ready) {
        ctx.progress("Waiting for the synthetic page-ready signal.");
        await ctx.waitFor(
          () => document.body?.dataset?.runnerReady === "true"
            || Boolean(document.querySelector("[data-runner-complete]")),
          [],
          {
            timeoutMs: 60000,
            intervalMs: 150,
            description: "the synthetic page-ready signal",
          },
        );
        continue;
      }
      if (page.hasNext) {
        await ctx.followLink("a[data-runner-next]");
        continue;
      }
      throw new Error(`The test page '${page.pageKind || "unknown"}' had no next step.`);
    }
    throw new Error("The test flow exceeded its page limit.");
  },
};
