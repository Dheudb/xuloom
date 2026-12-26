const { redact } = require("../freefall/redact");

// Only send display fields to the bar. Neither the request nor the provider
// response object belongs in the renderer.
function traceEntry(row, key) {
  const clean = (value) =>
    redact(value || "", key)
      .replace(/\b[a-z][\w+.-]*:(?:\\?\/){2}[^\s"'<>]*/gi, "[url]")
      .replace(/\bdata:[^\s"'<>]+/gi, "[data]")
      .replace(
        /((?:password|passwd|secret|token|api[_ -]?key)["']?\s*[:=]\s*["']?)[^\r\n"']+/gi,
        "$1[redacted]",
      );
  return {
    frame: row.frame,
    win32Error:
      Number.isInteger(row.win32Error) &&
      row.win32Error > 0 &&
      row.win32Error <= 0xffffffff
        ? row.win32Error
        : undefined,
    intent: ["task", "redirect"].includes(row.intent) ? row.intent : undefined,
    model: clean(row.model).slice(0, 120),
    state: row.state,
    elapsed: row.elapsed,
    completed: row.completed,
    requested: row.requested,
    partial: row.partial,
    ...(row.screenProgress && {
      screenProgress: {
        afterFrame: row.screenProgress.afterFrame,
        lastPassiveActionDurationMs:
          row.screenProgress.lastPassiveActionDurationMs,
        comparisonIntervalMs: row.screenProgress.comparisonIntervalMs,
        consecutiveNoObviousChange:
          row.screenProgress.consecutiveNoObviousChange,
        totalPassiveActionDurationMs:
          row.screenProgress.totalPassiveActionDurationMs,
        totalLowDifferenceComparisonIntervalMs:
          row.screenProgress.totalLowDifferenceComparisonIntervalMs,
        meanPixelDifference: row.screenProgress.meanPixelDifference,
        noObviousChange: row.screenProgress.noObviousChange === true,
        measurement: "96x60 grayscale thumbnail comparison",
      },
    }),
    line: row.line,
    detail: clean(row.detail).slice(0, 500),
    commands: clean(row.commands).trim().slice(0, 16000),
    discarded: clean(row.discarded).slice(0, 16000),
    answer: clean(row.answer).slice(0, 16000),
  };
}
module.exports = { traceEntry };
