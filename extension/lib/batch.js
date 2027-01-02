// Build a Phase 2 version-1 batch from a completed account-flow result.
// The coverage object keeps the full resource/interaction arrays; the runner UI
// shows only a shortened preview.

const BATCH_SOURCES = new Set(["netflix", "amazon.co.uk"]);

function buildFlow(flowName, part, fallbackStatus) {
  const flow = {
    flow: flowName,
    status: part.status || fallbackStatus,
    warnings: Array.isArray(part.warnings) ? [...part.warnings] : [],
    resources: Array.isArray(part.resources) ? part.resources : [],
    interactions: Array.isArray(part.interactions) ? part.interactions : [],
    memberships: Array.isArray(part.memberships) ? part.memberships : [],
  };
  if (part.stopReason) flow.stopReason = part.stopReason;
  if (part.dateRange && part.dateRange.first && part.dateRange.last) {
    flow.dateRange = {
      first: part.dateRange.first,
      last: part.dateRange.last,
    };
  }
  return flow;
}

export function buildBatchFromResult(result) {
  if (!result || !result.batchFlow || !BATCH_SOURCES.has(result.source)) return null;
  // A stopped/failed run has no exportable batch unless the flow caught the stop
  // and returned its collected output as a partial run.
  if (!["completed", "partial"].includes(result.runStatus)) return null;
  const coverage = result.coverage;
  if (!coverage || !["complete", "partial"].includes(coverage.status)) return null;

  const parts = Array.isArray(coverage.parts) && coverage.parts.length
    ? coverage.parts
    : [coverage];
  const flows = parts.map((part) => buildFlow(
    part.flow || result.batchFlow,
    part,
    coverage.status,
  ));

  const batch = {
    schemaVersion: 1,
    batchId: crypto.randomUUID(),
    source: result.source,
    collectedAt: new Date().toISOString(),
    flows,
  };
  if (result.context && typeof result.context === "object" && Object.keys(result.context).length) {
    batch.context = { ...result.context };
  }
  return batch;
}
