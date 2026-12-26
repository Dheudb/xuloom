function body(model, messages, tool) {
  const [system, ...turns] = messages;
  const input = turns.flatMap((turn) => {
    if (turn.outputItems) return turn.outputItems;
    if (turn.role === "tool")
      return [
        {
          type: "function_call_output",
          call_id: turn.tool_call_id,
          output: turn.content,
        },
      ];
    if (typeof turn.content === "string") return [turn];
    return [
      {
        role: turn.role,
        content: turn.content.map((part) => {
          if (part.type === "text")
            return { type: "input_text", text: part.text };
          if (part.type === "image_url")
            return { type: "input_image", image_url: part.image_url.url };
          throw Error("Unexpected input for OpenAI Responses.");
        }),
      },
    ];
  });
  return {
    model,
    store: false,
    instructions: system.content,
    input,
    ...(tool
      ? {
          parallel_tool_calls: false,
          tools: [
            {
              type: "function",
              name: tool.name,
              description: tool.description,
              parameters: tool.parameters,
              strict: false,
            },
          ],
        }
      : {}),
  };
}

async function read(response, signal) {
  const invalid = () => {
    throw Error("Invalid or incomplete OpenAI response.");
  };
  const result = await response.json().catch(invalid);
  signal.throwIfAborted();
  if (
    result?.status !== "completed" ||
    result.error ||
    !Array.isArray(result.output)
  )
    invalid();
  const text = [],
    calls = [];
  for (const item of result.output) {
    if (!item || (item.status != null && item.status !== "completed"))
      invalid();
    if (item.type === "reasoning") continue;
    if (item.type === "function_call") {
      if (
        typeof item.call_id !== "string" ||
        !item.call_id.trim() ||
        typeof item.arguments !== "string"
      )
        invalid();
      calls.push({
        type: "function",
        id: item.call_id,
        function: { name: item.name, arguments: item.arguments },
      });
      continue;
    }
    if (
      item.type !== "message" ||
      item.role !== "assistant" ||
      !Array.isArray(item.content)
    )
      invalid();
    for (const part of item.content) {
      if (part?.type !== "output_text" || typeof part.text !== "string")
        invalid();
      text.push(part.text);
    }
  }
  return {
    role: "assistant",
    content: text.join("\n"),
    tool_calls: calls,
    outputItems: result.output,
  };
}
module.exports = { body, read };
