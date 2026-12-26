const { normalizeBaseUrl, openAIBase } = require("../gateway-url");
const {
  endpoint,
  localModel,
  discover,
  ollamaInfo,
} = require("../local-services");

const reasoning = require("./reasoning");
const lines = {
  cdn: "https://apic1.ohmycdn.com/v1",
  direct: "https://api.ohmygpt.com/v1",
};
const presets = {
  direct: {
    name: "DeepSeek",
    base: "https://api.deepseek.com",
    models: ["deepseek-flash", "deepseek-v4-pro"],
  },
  gateway: {
    name: "OhMyGPT",
    models: [
      "deepseek/deepseek-v4.1-flash-1214",
      "openai/gpt-6.1-terra",
      "openai/gpt-4.1",
      "openai/gpt-4.1-mini",
      "openai/gpt-4o",
      "google/gemini-2.5-flash",
    ],
  },
  openai: {
    name: "OpenAI",
    base: openAIBase,
    models: [
      "gpt-4.1",
      "gpt-4.1-mini",
      "gpt-4o",
      "gpt-4o-mini",
      "gpt-5",
      "gpt-5-mini",
    ],
  },
  gemini: {
    name: "Google Gemini",
    base: "https://generativelanguage.googleapis.com/v1beta/openai",
    models: ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.5-flash-lite"],
  },
  qwen: {
    name: "Qwen",
    base: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    models: ["qwen3-vl-plus", "qwen3-vl-flash", "qwen-vl-max", "qwen-vl-plus"],
  },
  ollama: { name: "Ollama", base: endpoint("ollama") + "/v1", models: [] },
  compatible: { name: "OpenAI-compatible", models: [] },
};
function gatewayLine(line) {
  if (!Object.hasOwn(lines, line)) throw Error("Choose an OhMyGPT endpoint.");
  return lines[line];
}
function validId(id) {
  return (
    typeof id === "string" &&
    /^[a-zA-Z0-9_][a-zA-Z0-9_.:/@+-]{0,199}$/.test(id) &&
    !/^sk-/i.test(id)
  );
}
function resolveVision(
  { host, model, base, effort, line = "cdn" },
  catalog = false,
) {
  if (!Object.hasOwn(presets, host)) throw Error("Choose a task provider.");
  const p = presets[host];
  const root =
    host === "gateway"
      ? gatewayLine(line)
      : host === "compatible" || host === "direct"
        ? normalizeBaseUrl(base || p.base)
        : p.base;
  if (
    !catalog &&
    (!validId(model) || (host === "ollama" && !localModel(model)))
  )
    throw Error("Choose a model or enter a valid model ID.");
  return {
    host,
    model,
    base: root,
    ...(!catalog && { effort: reasoning.choice(host, model, effort) }),
    name: p.name,
    optional: host === "ollama" || host === "compatible",
  };
}
function currentVision(c) {
  const fallback = c.deepseekGateway
    ? {
        host: "gateway",
        model: c.deepseekGatewayModel || presets.gateway.models[0],
      }
    : {
        host: "direct",
        model: "deepseek-flash",
        base: c.deepseekBaseUrl || presets.direct.base,
      };
  return resolveVision({
    ...(c.pilotVision || fallback),
    ...(c.deepseekBaseUrl &&
      (c.pilotVision?.host === "direct" || !c.pilotVision) && {
        base: c.deepseekBaseUrl,
      }),
    line: c.gatewayLine || "cdn",
  });
}
function sameEndpoint(a, b) {
  return a.host === b.host && a.base === b.base;
}
function recipient(r) {
  if (
    r.host === "direct" &&
    r.base === presets.direct.base &&
    r.model === "deepseek-flash"
  )
    return "DeepSeek";
  if (r.host === "gateway" && r.base === lines.cdn) {
    if (r.model === "openai/gpt-6.1-terra") return "GPT Terra · OhMyGPT";
    if (r.model === presets.gateway.models[0])
      return "DeepSeek · apic1.ohmycdn.com";
  }
  return r.name + " · " + r.model + " · " + r.base;
}
async function catalog(r, key, request = fetch) {
  if (r.host === "ollama") {
    const { models, error } = await discover("ollama", request, false);
    if (error) throw Error(error);
    const list = [];
    for (const id of models.slice(0, 128)) {
      try {
        const { caps, thinking } = await ollamaInfo(id, request);
        list.push({
          id,
          ...(thinking && { thinking }),
          vision: caps.includes("vision") && caps.includes("tools"),
        });
      } catch {}
    }
    if (!list.length) throw Error("No verified local models.");
    return list.sort((a, b) => Number(b.vision) - Number(a.vision));
  }
  const res = await request(r.base + "/models", {
    headers: key ? { Authorization: "Bearer " + key } : {},
    redirect: "error",
    signal: AbortSignal.timeout(12000),
  });
  if (!res.ok) throw Error(r.name + " · HTTP " + res.status);
  const body = await res.json();
  const list = [
    ...new Set(
      (Array.isArray(body.data) ? body.data : [])
        .map((x) => x?.id)
        .filter(validId),
    ),
  ]
    .sort()
    .slice(0, 1500);
  if (!list.length)
    throw Error("No models returned. Enter a model ID manually.");
  return list.map((id) => ({ id }));
}
// Recheck local capabilities immediately before sending the task, including after restart.
async function checkLocal(r, vision, request = fetch, signal) {
  if (r.host !== "ollama") return;
  const { caps, thinking } = await ollamaInfo(r.model, request, signal);
  if (
    !reasoning.allowed(
      reasoning.describe(r.host, r.model, thinking),
      r.effort ?? "auto",
    )
  )
    throw Error("Ollama · Check the model’s thinking options in Settings.");
  if (vision && (!caps.includes("vision") || !caps.includes("tools")))
    throw Error(
      "Ollama · This model is text only in Pilot. Turn off Vision or choose a local model with vision and tools.",
    );
}
module.exports = {
  lines,
  presets,
  resolveVision,
  currentVision,
  sameEndpoint,
  recipient,
  catalog,
  checkLocal,
  gatewayLine,
};
