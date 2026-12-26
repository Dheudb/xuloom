async function probe(key) {
  const { OpenAIResponses } = require("../vercel");
  const { parse } = require("./dsl");
  const { decision } = require("./session");
  const { nativeImage } = require("electron");
  const image = nativeImage.createFromBitmap(Buffer.alloc(128 * 128 * 4, 255), {
    width: 128,
    height: 128,
  });
  const client = new OpenAIResponses(key, { pilotEnv: {} });
  const wire = client.pilot.wire;

  const times = {};
  wire.warm();
  try {
    const body = {
      model: "gpt-6.1-sol",
      store: false,
      parallel_tool_calls: false,
      service_tier: "default",
      reasoning: { effort: "low" },
      text: { verbosity: "low" },
      max_output_tokens: 768,

      instructions:
        "You operate a simulated desktop. For this request use the desktop tool once with exactly this command batch and no other text:\nmove 100,100 fast\ninspect",
    };
    const input = [
      {
        role: "user",
        content: [
          { type: "input_text", text: "Produce the test batch." },
          { type: "input_image", image_url: image.toDataURL() },
        ],
      },
    ];
    const result = await wire.send(
      body,
      [],
      () => input,
      AbortSignal.timeout(30000),
      times,
      () => {},
    );
    if (result?.status !== "completed")
      return {
        failed: true,
        transport: times.transport,
        grammar: wire.grammar,
        wrapped: wire.wrapped,
        status: result?.status,
        reason: result?.incomplete_details?.reason,
        code: result?.error?.code,
        types: result?.output?.map((o) => o.type),
        tokens: result?.usage?.total_tokens,
      };
    const { call } = decision(result);
    const steps = parse(call.input);
    if (
      steps.length !== 2 ||
      steps[0].action !== "move" ||
      steps[1].action !== "inspect"
    )
      throw Error("Unexpected test command sequence");
    const reply = {
      type:
        call.type === "function_call"
          ? "function_call_output"
          : "custom_tool_call_output",
      call_id: call.call_id,
      output: "Both commands simulated. Test completed.",
    };
    const second = {};
    const final = await wire.send(
      {
        ...body,
        instructions:
          "The simulation finished. Reply with OK as a normal message without calling tools.",
      },
      [reply, ...input],
      () => input,
      AbortSignal.timeout(25000),
      second,
      () => {},
    );
    if (decision(final).call) throw Error("Unexpected action on completion.");
    return {
      transport: times.transport,
      grammar: wire.grammar,
      wrapped: wire.wrapped,
      actions: steps.length,
      connectMs: Math.round(times.connect || 0),
      followupMs: Math.round(second.response),
      followupTransport: second.transport,
      firstMs: Math.round(times.first || 0),
      totalMs: Math.round(times.response),
      tokens: result.usage?.total_tokens,
    };
  } finally {
    wire.close();
  }
}
module.exports = { probe };
