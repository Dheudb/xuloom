// Shared by the macOS model picker and the request builder. Persist a single
// choice so an old level cannot override a later Non-think selection.
const pilotReasoning = (() => {
  const isInkling = (host, model) =>
    host === "compatible" && model === "thinkingmachines/Inkling-2-Small";
  const standard = ["low", "medium", "high"];
  const extended = [...standard, "xhigh"];
  const budgets = { low: 1024, medium: 4096, high: 8192 };
  function describe(host, model, local) {
    const id = String(model || "")
      .toLowerCase()
      .replace(/^(?:openai|deepseek|google|qwen)\//, "");
    const rule = (levels, off = true, initial = "auto", format = "effort") => ({
      levels,
      off,
      initial,
      format,
    });
    const unsupported = rule([], false);
    if (!id) return unsupported;
    if (isInkling(host, model))
      return rule(["minimal", ...standard], true, "minimal", "inkling");
    if (host === "ollama") {
      if (local === false) return unsupported;
      if (/^gpt-oss/.test(id)) return rule(standard, false);
      if (local?.levels?.length) return rule(local.levels, local.off);
      return rule(["on"]);
    }
    if (host === "direct" || /^deepseek-(?:v4|flash|pro)/.test(id))
      return rule(["low", "high", "max"], true, "none", "deepseek");
    if (/^gpt-6\.1-terra/.test(id)) return rule(extended, true, "low");
    if (/^gpt-4|^gpt-5.*(?:chat|realtime)|^qwen-vl-/.test(id))
      return unsupported;
    if (/^gpt-5\.1(?:-|$)/.test(id)) return rule(standard);
    if (/^gpt-(?:[6-9]|5\.)/.test(id))
      return rule(extended, !/-pro(?:-|$)/.test(id));
    if (/^gpt-5(?:-|$)/.test(id)) return rule(["minimal", ...standard], false);
    if (/^(?:gpt-oss|o[134])/.test(id)) return rule(standard, false);
    if (/^gemini-2\.5-/.test(id)) return rule(standard, !id.includes("-pro"));
    if (/^gemini-[34]/.test(id)) return rule(standard, false);
    if (
      (host === "qwen" || host === "compatible") &&
      /^qwen3(?:-vl|\.[56])/.test(id)
    )
      return rule(standard, true, "auto", "qwen");
    if (host === "compatible" || host === "gateway")
      return rule(standard, true, "auto", "compatible");
    return unsupported;
  }
  function allowed(rule, choice) {
    return (
      choice === "auto" ||
      (choice === "none" && rule.off) ||
      rule.levels.includes(choice)
    );
  }
  function choice(host, model, effort) {
    const rule = describe(host, model);
    const value = effort ?? rule.initial;
    // The live Ollama catalog provides the per-model levels.
    if (host === "ollama" && [...extended, "minimal", "max"].includes(value))
      return value;
    if (!allowed(rule, value))
      throw Error("Choose a supported thinking mode for this model.");
    return value;
  }
  function fields({ host, model, effort }) {
    const value = choice(host, model, effort);
    if (value === "auto") return {};
    const { format } = describe(host, model);
    const on = value !== "none";
    if (format === "deepseek")
      return {
        thinking: { type: on ? "enabled" : "disabled" },
        ...(on && { reasoning_effort: value }),
      };
    if (format === "qwen")
      return {
        enable_thinking: on,
        ...(on && { thinking_budget: budgets[value] }),
      };
    return { reasoning_effort: value === "on" ? "low" : value };
  }
  return { describe, allowed, choice, fields, isInkling };
})();
if (typeof module !== "undefined") module.exports = pilotReasoning;
