// One extra interactive attempt per interruption, separate from vendor
// grammar/format negotiation. Never wait less than a server's Retry-After.
function retryAfter(value) {
  if (!value) return 0;
  if (/^\d+$/.test(value)) return Number(value) * 1000;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - Date.now()) : 0;
}
function recovery(error, stream, { aborted, retried, inkling, fallback }) {
  if (
    aborted ||
    stream.error ||
    retried ||
    fallback ||
    error?.name === "AbortError"
  )
    return;
  const prefix = stream.started;
  if (prefix && (!stream.receipt.completed || stream.receipt.remaining !== 0))
    return;
  const protocol = inkling && error instanceof inkling.StreamFault;
  const code = error.cause?.code || error.code;
  const transient =
    error.status === 429 ||
    (error.status >= 500 && error.status <= 599) ||
    [
      "UND_ERR_SOCKET",
      "ECONNRESET",
      "ETIMEDOUT",
      "EPIPE",
      "UND_ERR_CONNECT_TIMEOUT",
      "PILOT_IDLE",
    ].includes(code);
  if (!protocol && !transient) return;
  if (error.retryMs > 2000) return;
  return {
    mode: prefix ? "replan" : "retry",
    fallback: !!protocol,
    wait: protocol
      ? 0
      : Math.max(error.retryMs || 0, 250 + Math.round(Math.random() * 100)),
  };
}

// Watch for a silent upstream independently of the whole-request limit.
// Track reads, not tokens. The existing signal still cancels immediately.
function watch(signal, times, first = 30000, idle = 20000) {
  const ctl = new AbortController();
  const start = performance.now();
  let timer;
  function arm(ms) {
    clearTimeout(timer);
    timer = setTimeout(
      () =>
        ctl.abort(
          Object.assign(Error("Vision stream timed out."), {
            code: "PILOT_IDLE",
          }),
        ),
      ms,
    );
    timer.unref?.();
  }
  arm(first);
  times.received = () => {
    times.firstPacket ??= performance.now() - start;
    arm(idle);
  };
  return {
    signal: AbortSignal.any([signal, ctl.signal]),
    close() {
      clearTimeout(timer);
      delete times.received;
    },
  };
}
function counts(usage) {
  const token = (n) => (Number.isSafeInteger(n) && n >= 0 ? n : undefined);
  const input = token(usage?.input_tokens),
    output = token(usage?.output_tokens);
  const cached = token(usage?.input_tokens_details?.cached_tokens);
  const writes = token(usage?.input_tokens_details?.cache_write_tokens);
  const reasoning = token(
    usage?.reasoning_tokens ?? usage?.output_tokens_details?.reasoning_tokens,
  );
  return {
    inputTokens: input,
    outputTokens: output,
    cachedTokens: cached <= input ? cached : undefined,
    writtenTokens: writes <= input ? writes : undefined,
    reasoningTokens: reasoning <= output ? reasoning : undefined,
  };
}
module.exports = { watch, retryAfter, recovery, counts };
