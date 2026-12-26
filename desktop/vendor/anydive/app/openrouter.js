const ChatCompletions = require("./chat-completions");
const { routerModels } = require("./providers");

async function catalog(request = fetch) {
  const response = await request("https://openrouter.ai/api/v1/models", {
    signal: AbortSignal.timeout(8000),
    redirect: "error",
  });
  if (!response.ok) throw Error("OpenRouter model list unavailable.");
  return routerModels((await response.json()).data);
}

class OpenRouter extends ChatCompletions {
  static visualDesktop =
    process.platform === "win32" ? require("./vision-desktop") : undefined;
  static stream = true;
  static label = "OpenRouter";
  static endpoint = "https://openrouter.ai/api/v1/chat/completions";
  static headers = { "X-Title": "AnyDive" };
  static rate = 24000;
  options() {
    return ["google/gemini-3.5-flash", "google/gemini-4-neon"].includes(
      this.model,
    )
      ? { reasoning: { effort: "low" } }
      : {};
  }
  async voiceReady() {
    if (!this.audioEnabled)
      throw Error("Choose an OpenRouter model with audio input in Settings.");
  }
}
module.exports = { OpenRouter, catalog };
