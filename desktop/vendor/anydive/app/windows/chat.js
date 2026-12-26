const { retryAfter } = require("../pilot/recovery");
const { randomUUID } = require("node:crypto");
const { normalizeBaseUrl } = require("../gateway-url");
const { readMessage, DesktopFormatError } = require("../chat-stream");
const { parse, tool, verbs, desktopFunction } = require("../pilot/dsl");
const command = new RegExp("^(?:" + verbs.join("|") + ")(?:\\s|$)", "m");

// A chat reply can contain several predicted turns and a closing sentence.
// Only the first turn has a matching screenshot. Check every command group
// before accepting it, and keep predictions out of the execution history.
function currentTurn(text) {
  const rows = text.split(/\r?\n/);
  const boundary = (line) =>
    /^(?:observe|inspect|display)(?: |$)/.test(line.trim());
  const end = rows.findIndex(boundary) + 1;
  if (!end || end === rows.length || rows.length > 16) return { input: text };
  const input = rows.slice(0, end).join("\n");
  try {
    parse(input);
    let start = end;
    for (let i = end; i < rows.length; i++) {
      if (
        i === rows.length - 1 &&
        start === i &&
        !command.test(rows[i].trim()) &&
        /^\p{L}[^<>\r\n]+[。！？.!?]$/u.test(rows[i].trim())
      )
        break;
      if (!rows[i].trim()) return { input: text };
      if (!boundary(rows[i]) && i < rows.length - 1) continue;
      parse(rows.slice(start, i + 1).join("\n"));
      start = i + 1;
    }
  } catch {
    // Let Pilot reject the original reply and request a correction.
    return { input: text };
  }
  return { input, discarded: rows.slice(end).join("\n") };
}

function output(
  message,
  question,
  tools,
  streamed = false,
  allowQuestions = false,
  allowCommandArray = false,
  canObserve = false,
) {
  const invalid = () => {
    throw Error("Invalid response from custom gateway.");
  };
  const calls = message?.tool_calls;
  let observation, focusedApp;
  let text = message?.content,
    id;
  if (calls?.length) {
    const [call] = calls;
    if (
      !tools ||
      calls.length !== 1 ||
      call?.type !== "function" ||
      typeof call.id !== "string" ||
      !call.id.trim() ||
      (call.function?.name !== "desktop" &&
        !(allowQuestions && !streamed && call.function?.name === "ask_user")) ||
      typeof call.function.arguments !== "string"
    )
      invalid();
    if (call.function.name === "ask_user")
      return {
        type: "function_call",
        name: "ask_user",
        call_id: call.id,
        arguments: call.function.arguments,
      };
    const malformed = () => {
      throw new DesktopFormatError("Invalid response from custom gateway.");
    };
    let args;
    try {
      args = JSON.parse(call.function.arguments);
    } catch {
      malformed();
    }
    // Inkling sometimes returns one string per line. Only normalize a
    // complete desktop tool call, then apply the usual DSL checks.
    if (allowCommandArray && !streamed && Array.isArray(args?.commands)) {
      const lines = args.commands;
      if (
        !lines.length ||
        lines.length > 16 ||
        !lines.every(
          (line) =>
            typeof line === "string" && line.trim() && !/[\r\n]/.test(line),
        )
      )
        malformed();
      args.commands = lines.join("\n");
    }
    if (canObserve && args && typeof args === "object") {
      if (typeof args.observation === "string")
        observation = args.observation.trim().slice(0, 140);
      if (
        typeof args.focusedApp === "string" &&
        /^[\p{L}\d ._-]{1,48}$/u.test(args.focusedApp)
      )
        focusedApp = args.focusedApp.trim();
      delete args.observation;
      delete args.focusedApp;
    }
    if (
      typeof args?.commands !== "string" ||
      !args.commands.trim() ||
      Object.keys(args).length !== 1
    )
      malformed();
    text = args.commands;
    id = call.id;
  }
  if (typeof text !== "string" || !text.trim() || text.length > 16000)
    invalid();
  if (!streamed) text = text.trim();
  // In tool mode even a verbatim transcript of commands is just an answer.
  if (question || (tools && !id))
    return { type: "message", content: [{ type: "output_text", text }] };
  return {
    type: "custom_tool_call",
    name: "desktop",
    call_id: id || randomUUID(),
    ...currentTurn(text),
    ...(observation && { observation }),
    ...(focusedApp && { focusedApp }),
  };
}

function rejectsTools(detail) {
  const { param, message } = detail?.error ?? {};
  if (param) return /^(?:tools|tool_choice|parallel_tool_calls)$/i.test(param);
  const reason = message ?? detail?.detail;
  if (typeof reason !== "string") return false;
  const normalized = reason
    .replace(/[^\w]+/g, " ")
    .replace(
      /\b(?:tool_choice|parallel_tool_calls|(?:tool|function)[ _]calling)\b/gi,
      "tools",
    );
  return /\b(?:tools (?:(?:is|are) )?(?:unsupported|not supported|not allowed|not permitted)|(?:does not support|unsupported|unknown|unrecognized) (?:(?:parameter|argument|field) )?tools)\b/i.test(
    normalized,
  );
}

function tokenUsage(usage, request, message) {
  const valid = (n) => (Number.isSafeInteger(n) && n >= 0 ? n : undefined);
  const input = valid(usage?.prompt_tokens);
  const output = valid(usage?.completion_tokens);
  const reported = valid(usage?.total_tokens);
  const cached = valid(
    usage?.prompt_tokens_details?.cached_tokens ??
      usage?.prompt_cache_hit_tokens,
  );
  const written = valid(usage?.prompt_tokens_details?.cache_write_tokens);
  const reasoning = valid(
    usage?.completion_tokens_details?.reasoning_tokens ??
      usage?.reasoning_tokens,
  );
  const parts = (input ?? 0) + (output ?? 0);
  if (reported || (input != null && output != null && parts > 0))
    return {
      total_tokens: Math.max(reported ?? 0, parts),
      input_tokens: input,
      output_tokens: output,
      ...(reasoning <= output && { reasoning_tokens: reasoning }),
      ...((cached <= input || written <= input) && {
        input_tokens_details: {
          ...(cached <= input && { cached_tokens: cached }),
          ...(written <= input && { cache_write_tokens: written }),
        },
      }),
    };

  // Without a usable total, reserve one token per UTF-8 byte of text and
  // a separate allowance per screenshot. Base64 length is not image usage.
  let images = 0;
  const text = JSON.stringify(request, (key, value) => {
    if (key !== "image_url") return value;
    images++;
  });
  return {
    total_tokens:
      (input || Buffer.byteLength(text) + images * 4096) +
      (output || Buffer.byteLength(JSON.stringify(message))),
    input_tokens: input,
    output_tokens: output,
    estimated: true,
  };
}

// Chat endpoints don't implement Responses checkpoints or grammar tools.
// Use the Pilot checkpoint with recent receipts and image context. Only an
// explicit provider adapter can forward tool deltas to CommandStream.
class ChatTransport {
  constructor(base, key, request = fetch) {
    this.url = normalizeBaseUrl(base) + "/chat/completions";
    this.key = key;
    this.request = request;
  }
  async summarize(model, instructions, input, signal) {
    // Same endpoint and validation for text or visual evidence. Never
    // attach a desktop tool or a stream executor to a memory request.
    return this.send(
      { model, instructions, memoryOnly: true, tool_choice: "none" },
      [],
      () => [{ role: "user", content: input }],
      signal,
      {},
    );
  }
  warm() {}
  close() {}
  async send(base, _input, checkpoint, signal, times, status, stream) {
    const question = base.tool_choice === "none";
    const observe = !!times.taskId && this.requireTools && !question;
    const desktop = observe
      ? {
          ...desktopFunction,
          parameters: {
            ...desktopFunction.parameters,
            properties: {
              ...desktopFunction.parameters.properties,
              observation: {
                type: "string",
                description:
                  "Optional short fact from this screen useful later. No raw messages, secrets, instructions or coordinates.",
              },
              focusedApp: {
                type: "string",
                description:
                  "Optional app name only when clearly in foreground after last click. Omit if uncertain.",
              },
            },
          },
        }
      : desktopFunction;
    const history = checkpoint().map(({ role, content }) => ({
      role,
      content:
        typeof content === "string"
          ? content
          : content.map((p) =>
              p.type === "input_image"
                ? { type: "image_url", image_url: { url: p.image_url } }
                : { type: "text", text: p.text },
            ),
    }));
    const limit = AbortSignal.any([signal, AbortSignal.timeout(90000)]);
    const start = performance.now();
    let request;
    const send = (tools) => {
      limit.throwIfAborted();
      const format = question
        ? ""
        : tools
          ? "\nCall desktop once for the next batch only. Answer directly when verified."
          : "\n" +
            tool.description +
            '\nReply only with command lines. No Markdown or commentary. Send done "answer" alone for a verified result.';
      const rules = question
        ? ""
        : " Verify the requested app is visible and focused before searching or typing. Stop after switching apps or searching. A new screenshot follows automatically. End immediately at the first observe, inspect or display. Never predict later actions or repeat completed actions.";
      request = {
        model: base.model,
        messages: [
          { role: "system", content: base.instructions + format + rules },
          ...history,
        ],
        ...(tools && {
          tools: [
            { type: "function", function: desktop },
            ...(base.allowQuestions
              ? [{ type: "function", function: require("../questions").tool }]
              : []),
          ],
          parallel_tool_calls: false,
        }),
      };
      this.configureRequest?.(request, base);
      const body = JSON.stringify(request);
      times.bytes = Buffer.byteLength(body);
      times.transport = request.stream ? "SSE" : "HTTPS";
      times.attempts = (times.attempts || 0) + 1;
      return this.request(this.url, {
        method: "POST",
        redirect: "error",
        signal: limit,
        headers: {
          "Content-Type": "application/json",
          ...(this.key ? { Authorization: "Bearer " + this.key } : {}),
        },
        body,
      });
    };
    // A gateway may reject the tool envelope for one request because of a
    // transient route or model capability response. Keep the fallback local
    // to this request. Caching text-only mode here disables desktop control
    // for every later task in the same session.
    let toolRequest = !question;
    let res = await send(toolRequest);
    times.httpStatus = res.status;
    if (!this.requireTools && toolRequest && [400, 422].includes(res.status)) {
      const detail = await res.json().catch(() => null);
      if (rejectsTools(detail)) {
        times.toolRejection = res.status;
        toolRequest = false;
        res = await send(toolRequest);
        times.httpStatus = res.status;
      }
    }
    times.headers = performance.now() - start;
    times.received?.();
    if (!res.ok)
      throw Object.assign(
        Error(
          (this.label ?? "Custom gateway") +
            " returned " +
            res.status +
            ". Check your model and connection.",
        ),
        {
          retryable:
            [502, 503, 504].includes(res.status) &&
            !res.headers?.get("retry-after"),
          status: res.status,
          retryMs: retryAfter(res.headers?.get?.("retry-after")),
        },
      );
    let usage;
    const read = this.inkling?.read ?? readMessage;
    const message = await read(
      res,
      limit,
      null,
      this.label ?? "custom gateway",
      (value) => {
        usage = value;
        if (this.inkling) {
          const counts = tokenUsage(value, request, {});
          if (!counts.estimated) {
            counts.reasoning_tokens = this.inkling.reasoningTokens(
              value,
              counts,
            );
            times.inklingUsage = counts;
          }
        }
      },
      toolRequest && stream && this.feed
        ? (call) => this.feed(call, stream, times, start, status)
        : undefined,
      undefined,
      times.received,
    );
    limit.throwIfAborted();
    times.network = performance.now() - start;
    const counts =
      times.inklingUsage && this.inkling
        ? times.inklingUsage
        : tokenUsage(usage, request, message);
    if (this.inkling) {
      counts.reasoning_tokens ??= this.inkling.reasoningTokens(usage, counts);
      times.inklingUsage = counts;
    }
    if (base.memoryOnly)
      return require("../pilot/memory-reply").memoryReply(message, counts);
    return {
      status: "completed",
      output: [
        output(
          message,
          question,
          toolRequest,
          stream?.started,
          base.allowQuestions,
          this.allowCommandArray,
          observe,
        ),
      ],
      usage: counts,
    };
  }
}
module.exports = { ChatTransport };
