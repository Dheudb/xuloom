class DesktopFormatError extends Error {}
const maxBytes = 1024 * 1024;

function invalid() {
  throw Error("The model sent an invalid response.");
}

function parse(text) {
  try {
    return JSON.parse(text);
  } catch {
    invalid();
  }
}

const object = (value) =>
  !!value && typeof value === "object" && !Array.isArray(value);

async function* events(body, signal, onBytes) {
  if (!body?.getReader) invalid();
  const reader = body.getReader();
  const cancel = () => reader.cancel().catch(() => {});
  signal?.addEventListener("abort", cancel, { once: true });
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0,
    partial = "",
    data = "",
    lastCR = false;
  try {
    while (true) {
      signal?.throwIfAborted();
      const { done, value } = await reader.read();
      signal?.throwIfAborted();
      if (done) break;
      if (value.byteLength) onBytes?.();
      size += value.byteLength;
      if (size > maxBytes) throw Error("The model response was too large.");
      let text = decoder.decode(value, { stream: true });
      if (!text) continue;
      if (lastCR && text[0] === "\n") text = text.slice(1);
      lastCR = text.endsWith("\r");
      let start = 0;
      for (const sep of text.matchAll(/\r\n?|\n/g)) {
        const line = partial + text.slice(start, sep.index);
        partial = "";
        start = sep.index + sep[0].length;
        if (line.startsWith("data:") || line === "data") {
          data += "\n" + line.slice(line[5] === " " ? 6 : 5);
        } else if (/^event:\s*error\s*$/i.test(line)) {
          throw Error("The model stream failed.");
        } else if (!line && data) {
          signal?.throwIfAborted();
          if (data.trim() === "[DONE]") return;
          yield parse(data);
          data = "";
        }
      }
      partial += text.slice(start);
    }
  } finally {
    signal?.removeEventListener("abort", cancel);
    cancel();
    reader.releaseLock();
  }
}

function appendTool(call, part) {
  if (
    !object(part) ||
    (part.index !== undefined && part.index !== 0) ||
    (part.type != null && part.type !== "function")
  )
    throw Error("Unsupported tool request.");
  if (part.id != null) {
    if (typeof part.id !== "string" || (call.id && call.id !== part.id))
      throw Error("Unsupported tool request.");
    call.id = part.id;
  }
  const fn = part.function ?? {};
  if (!object(fn)) invalid();
  for (const key of ["name", "arguments"]) {
    if (fn[key] == null) continue;
    if (typeof fn[key] !== "string") invalid();
    call.function[key] += fn[key];
  }
  if (part.extra_content != null) call.extra_content = part.extra_content;
}

async function readMessage(
  response,
  signal,
  onText,
  label = "the model",
  onUsage,
  onToolDelta,
  normalizeChunk,
  onBytes,
) {
  const type = response.headers?.get?.("content-type") ?? "";
  if (!/^\s*text\/event-stream\s*(?:;|$)/i.test(type)) {
    signal?.throwIfAborted();
    let result;
    try {
      result = await response.json();
    } catch {
      signal?.throwIfAborted();
      throw Error("Invalid response from " + label + ".");
    }
    signal?.throwIfAborted();
    const choice = result?.choices?.[0];
    const message = choice?.message;
    if (!message) return message;
    const expected = message.tool_calls?.length ? "tool_calls" : "stop";
    if (
      !Array.isArray(result.choices) ||
      result.choices.length !== 1 ||
      result.error != null ||
      result.type === "error" ||
      choice.error != null ||
      (choice.index !== undefined && choice.index !== 0) ||
      (choice.finish_reason !== undefined &&
        choice.finish_reason !== expected) ||
      message.error != null ||
      message.refusal ||
      (message.role != null && message.role !== "assistant") ||
      message.function_call != null ||
      (message.tool_calls != null && !Array.isArray(message.tool_calls))
    )
      invalid();
    onUsage?.(result.usage);
    return message;
  }

  const message = { role: "assistant", content: null };
  let call,
    generation,
    finished = false;
  for await (const raw of events(response.body, signal, onBytes)) {
    signal?.throwIfAborted();
    const chunk = normalizeChunk ? normalizeChunk(raw) : raw;
    if (chunk?.error != null || chunk?.type === "error")
      throw Error("The model stream failed.");
    if (!Array.isArray(chunk?.choices)) invalid();
    if (chunk.id != null) {
      generation ??= chunk.id;
      if (typeof chunk.id !== "string" || generation !== chunk.id) invalid();
    }
    if (chunk.usage) onUsage?.(chunk.usage);
    if (!chunk.choices.length) continue;

    const [choice] = chunk.choices;
    if (
      chunk.choices.length !== 1 ||
      !object(choice) ||
      choice.error != null ||
      (choice.index !== undefined && choice.index !== 0)
    )
      invalid();
    const delta = choice.delta ?? {};
    if (
      !object(delta) ||
      choice.message != null ||
      delta.error != null ||
      delta.function_call != null ||
      delta.refusal ||
      (delta.role != null && delta.role !== "assistant")
    )
      invalid();

    // OhMyGPT can repeat an empty stop event before sending usage.
    // No content or new actions may follow the first finish.
    if (finished) {
      if (
        !call &&
        choice.finish_reason === "stop" &&
        Object.keys(delta).length === 0
      )
        continue;
      invalid();
    }
    for (const key of ["content", "reasoning", "reasoning_content"]) {
      if (delta[key] == null) continue;
      if (typeof delta[key] !== "string") invalid();
      message[key] = (message[key] ?? "") + delta[key];
    }
    if (delta.reasoning_details != null) {
      if (!Array.isArray(delta.reasoning_details)) invalid();
      message.reasoning_details ??= [];
      for (const detail of delta.reasoning_details)
        message.reasoning_details.push(detail);
    }
    if (delta.tool_calls != null) {
      if (!Array.isArray(delta.tool_calls) || delta.tool_calls.length > 1)
        throw Error("Unsupported tool request.");
      if (delta.tool_calls.length) {
        call ??= {
          id: "",
          type: "function",
          function: { name: "", arguments: "" },
        };
        appendTool(call, delta.tool_calls[0]);
        onToolDelta?.(call);
      }
    }
    if (delta.content) onText?.(message.content);
    signal?.throwIfAborted();

    if (choice.finish_reason == null) continue;
    if (call) {
      if (
        choice.finish_reason !== "tool_calls" ||
        !call.id.trim() ||
        !call.function.name.trim()
      )
        throw Error("Unsupported tool request.");
      try {
        if (!object(parse(call.function.arguments)))
          throw Error("Unsupported tool request.");
      } catch (error) {
        if (call.function.name === "desktop")
          throw new DesktopFormatError(error.message);
        throw error;
      }
      message.tool_calls = [call];
    } else if (choice.finish_reason !== "stop") invalid();
    // Some gateways send usage in a final event with an empty choices array.
    if (!onUsage) return message;
    finished = true;
  }
  if (finished) return message;
  throw Error("The model response ended early.");
}

module.exports = { readMessage, DesktopFormatError };
