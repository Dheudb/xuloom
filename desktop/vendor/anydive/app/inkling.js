function matches(route) {
  return require("./pilot/reasoning").isInkling(route?.host, route?.model);
}

// Only accept the launch credential for the exact destination it came with.
function sessionKey(route, input) {
  if (!matches(route) || !route.base.startsWith("https://")) return "";
  try {
    const { base, model, key } = JSON.parse(input);
    if (
      base === route.base &&
      model === route.model &&
      typeof key === "string" &&
      /^[!-~]{1,4096}$/.test(key)
    )
      return key;
  } catch {
    // Invalid pipe input must never reach logs or an error dialog.
  }
  return "";
}

// Keep the latest pointer position adjacent to the image. The pixels
// themselves don't include the system pointer.
function annotateFrame(messages) {
  const parts = messages.at(-1)?.content;
  if (!Array.isArray(parts) || parts.at(-1)?.type !== "image_url") return;
  const field = parts.findLast((item) => item.type === "text");
  let meta;
  try {
    meta = JSON.parse(field?.text);
  } catch {
    return;
  }
  const point = meta?.cursor;
  if (
    meta?.coordinate_system !== "normalized_1000" ||
    !Array.isArray(point) ||
    point.length !== 2 ||
    !point.every((n) => Number.isInteger(n) && n >= 0 && n <= 1000)
  )
    return;
  parts.push({
    type: "text",
    text: `Current cursor on full display: ${point.join(",")} (0..1000, hidden in pixels). Check the request against this state and completed actions. If satisfied, reply directly now. Otherwise give only the next necessary action.`,
  });
}

const { readMessage } = require("./chat-stream");
const policy = [
  "Use one newline-delimited string in desktop.commands. Use the full screen first. Each batch automatically returns a fresh full screen.",
  "Act on identifiable targets immediately. Reserve inspect for an essential small detail you cannot read. A crop costs another round. Avoid repeating a crop on unchanged content.",
  "After clicking an app icon check the main window on the new full screen. Return to the icon only if opening failed. When the result is visible, answer now. For moves verify the cursor metadata.",
  "Past reference images, if present, precede the latest full screen and its optional detail. Use only the latest full-screen coordinates for actions even when looking at a detail.",
].join(" ");

function recentCrops(messages) {
  const checkpoint = messages[1]?.content;
  if (typeof checkpoint !== "string") return [];
  let rows;
  try {
    rows = JSON.parse(checkpoint)?.history;
  } catch {
    return [];
  }
  if (!Array.isArray(rows)) return [];
  const crops = [];
  for (const r of rows.slice(-12)) {
    if (r?.completedTask || r?.commands?.startsWith?.("display "))
      crops.length = 0;
    if (
      !Number.isInteger(r?.completed) ||
      r.completed <= 0 ||
      typeof r.commands !== "string"
    )
      continue;
    const action = r.commands.split(/\r?\n/)[r.completed - 1]?.trim();
    const match = /^inspect (\d{1,4},\d{1,4},\d{1,4},\d{1,4})$/.exec(action);
    if (match) crops.push(match[1]);
  }
  return crops.slice(-3);
}

function configure(request, fallback) {
  // Keep the Auto output cap for the default Minimal setting.
  if (request.reasoning_effort === "minimal") request.max_tokens = 2048;
  request.stream = !fallback;
  if (!fallback) request.stream_options = { include_usage: true };
  else delete request.stream_options;
  if (!request.tools) return;
  const fn = request.tools[0].function;
  fn.description = fn.description.replace(
    "inspect [X,Y,W,H] for HD",
    "inspect X,Y,W,H only for unreadable essential details. W,H are width,height. X+W and Y+H must each be <=1000",
  );
  const sys = request.messages[0];
  sys.content =
    sys.content
      .replace(
        "Inspect after uncertain navigation.",
        "Check the fresh full screen after navigation.",
      )
      .replace(
        "After the answer, inspect the current screen",
        "After the answer, review the current screen",
      ) +
    "\n" +
    policy;
  const recent = recentCrops(request.messages);
  annotateFrame(request.messages);
  const current = request.messages.at(-1)?.content;
  if (Array.isArray(current) && recent.length)
    current.push({
      type: "text",
      text:
        "Recently inspected full-screen regions (X,Y,W,H): " +
        recent.join(" | ") +
        ". Compare the fresh screen to the recorded actions before requesting another crop.",
    });
}

// Static diagnostics only. Never include server text, keys or screenshots.
class StreamFault extends Error {
  constructor(reason) {
    super("Inkling stream · " + reason);
  }
}

async function read(
  res,
  signal,
  onText,
  label,
  onUsage,
  onToolDelta,
  normalizeUnused,
  onBytes,
) {
  if (
    !/^\s*text\/event-stream\s*(?:;|$)/i.test(
      res.headers?.get?.("content-type") ?? "",
    )
  )
    return readMessage(res, signal, onText, label, onUsage, onToolDelta);
  let finish,
    stage = "event format",
    blocked = false;
  function normalize(raw) {
    const choices = raw?.choices;
    if (raw?.error != null || raw?.type === "error") return raw;
    // Some gateways omit the empty choices list on a usage-only frame.
    if (
      raw?.usage &&
      choices == null &&
      Object.keys(raw).every((k) =>
        [
          "id",
          "object",
          "created",
          "model",
          "usage",
          "system_fingerprint",
          "choices",
        ].includes(k),
      )
    )
      return { ...raw, choices: [] };
    if (!Array.isArray(choices) || !choices.length) return raw;
    const c = choices[0],
      d = c?.delta;
    if (
      choices.length !== 1 ||
      c?.error != null ||
      d?.error != null ||
      d?.refusal ||
      c?.message?.refusal ||
      c?.finish_reason === "content_filter"
    ) {
      blocked = true;
      return raw;
    }
    // Tolerate only empty repeated finish markers, never a second action.
    if (
      finish &&
      c?.finish_reason === finish &&
      (c.index === 0 || c.index === undefined) &&
      Object.keys(c).every((k) =>
        ["index", "finish_reason", "delta", "logprobs"].includes(k),
      ) &&
      (d == null ||
        (typeof d === "object" &&
          !Array.isArray(d) &&
          Object.keys(d).length === 0))
    )
      return { ...raw, choices: [] };
    if (finish) blocked = true;
    if (c?.finish_reason != null) finish = c.finish_reason;
    stage =
      finish === "length"
        ? "output limit"
        : finish
          ? "finish event"
          : d?.tool_calls
            ? "tool delta"
            : "message delta";
    return raw;
  }
  try {
    return await readMessage(
      res,
      signal,
      onText,
      label,
      onUsage,
      onToolDelta,
      normalize,
      onBytes,
    );
  } catch (error) {
    signal.throwIfAborted();
    if (!blocked) {
      if (
        error.message === "The model response ended early." ||
        error.cause?.code === "UND_ERR_SOCKET"
      )
        throw new StreamFault("incomplete stream");
      if (
        error.message === "The model sent an invalid response." ||
        (finish === "length" && error.message === "Unsupported tool request.")
      )
        throw new StreamFault(stage);
    }
    throw error;
  }
}
// The reasoning breakdown is part of output, never an additional charge.
function reasoningTokens(usage, counts) {
  const n =
    usage?.completion_tokens_details?.reasoning_tokens ??
    usage?.reasoning_tokens;
  return Number.isSafeInteger(n) &&
    n >= 0 &&
    n <= (counts.output_tokens ?? counts.total_tokens)
    ? n
    : undefined;
}
module.exports = {
  reasoningTokens,
  matches,
  sessionKey,
  annotateFrame,
  configure,
  read,
  StreamFault,
};
