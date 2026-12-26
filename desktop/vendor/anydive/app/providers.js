const { languageCode } = require("./languages");
const { localModel, studioId } = require("./local-services");
const { normalizeBaseUrl, openAIBase } = require("./gateway-url");
const names = {
  deepseek: "DeepSeek",
  api: "OpenAI",
  vercel: "Vercel AI Gateway",
  custom: "OpenAI-compatible API",
  openrouter: "OpenRouter",
  routerlive: "OpenRouter",
  gemini: "Google Gemini",
};
const slots = {
  deepseek: "deepseekSecret",
  api: "secret",
  vercel: "gatewaySecret",
  custom: "customSecret",
  openrouter: "routerSecret",
  routerlive: "routerSecret",
  gemini: "geminiSecret",
};
const credentialSlots = [...new Set(Object.values(slots))];
const credentialStorage = (storage, slot) =>
  storage.scoped?.("provider/" + slot) ?? storage;
const variables = {
  deepseek: "DEEPSEEK_API_KEY",
  api: "OPENAI_API_KEY",
  vercel: "AI_GATEWAY_API_KEY",
  custom: "ANYDIVE_CUSTOM_API_KEY",
  openrouter: "OPENROUTER_API_KEY",
  routerlive: "OPENROUTER_API_KEY",
  gemini: "GEMINI_API_KEY",
};
const liveModels = {
  gemini: ["gemini-4-live", "gemini-3.8-live"],
  routerlive: ["google/gemini-3.8-live"],
};
const defaults = {
  deepseek: "deepseek-flash",
  api: "gpt-realtime-2.1",
  vercel: "google/gemini-4-neon-fast",
  custom: "",
  openrouter: "google/gemini-4-neon",
  gemini: liveModels.gemini[0],
  routerlive: liveModels.routerlive[0],
  ollama: "qwen3-vl:2b-instruct",
  studio: "",
  minicpm: "MiniCPM-o 4.5",
  chatgpt: "",
};
const deepseekBase = "https://api.deepseek.com";

function availableKey(config, env = process.env) {
  return ["gemini", "api", "openrouter", "vercel"].find(
    (id) => env[variables[id]] || config[slots[id]],
  );
}
function modelSettings(config, env = process.env) {
  return {
    ...defaults,
    ollama: config.model || defaults.ollama,
    api: env.ANYDIVE_MODEL || defaults.api,
    ...config.models,
  };
}
function customEnvRoot(env) {
  if (!env.ANYDIVE_CUSTOM_API_KEY || !env.ANYDIVE_CUSTOM_BASE_URL) return "";
  try {
    return normalizeBaseUrl(env.ANYDIVE_CUSTOM_BASE_URL);
  } catch {
    return "";
  }
}
function activeVariable(id, config, env) {
  if (id === "deepseek") {
    let base;
    try {
      base = normalizeBaseUrl(config.deepseekBaseUrl || deepseekBase);
    } catch {
      return null;
    }
    if (base !== deepseekBase) return null;
  }
  if (
    id === "custom" &&
    (!config.customBaseUrl || config.customBaseUrl !== customEnvRoot(env))
  )
    return null;
  return env[variables[id]] ? variables[id] : null;
}
function credentials(config, env = process.env) {
  const result = Object.fromEntries(
    Object.keys(slots).map((id) => [
      id,
      {
        saved: Boolean(config[slots[id]]),
        env: activeVariable(id, config, env),
      },
    ]),
  );
  result.custom.envBaseUrl = customEnvRoot(env);
  result.deepseek.baseUrl = config.deepseekBaseUrl || deepseekBase;
  return result;
}
function readKey(id, config, storage, env = process.env) {
  if (!Object.hasOwn(slots, id)) return null;
  const variable = activeVariable(id, config, env);
  if (variable) return env[variable];
  const value = config[slots[id]];
  if (!value) return "";
  const secret = credentialStorage(storage, slots[id]).decryptString(
    Buffer.from(value, "base64"),
  );
  return boundKey(id, config, secret);
}
function safeReadKey(id, config, storage, env = process.env) {
  try {
    return readKey(id, config, storage, env);
  } catch {
    return "";
  }
}
// Never reuse the DeepSeek or arbitrary gateway credential for speech.
function deepSeekVoiceKey(config, storage, temporary, env = process.env) {
  if (temporary) return temporary;
  const api = readKey("api", config, storage, env);
  if (api) return api;
  return config.customBaseUrl === openAIBase
    ? readKey("custom", config, storage, env)
    : "";
}
function boundKey(id, config, secret) {
  if (id !== "custom" && id !== "deepseek") return secret;
  const base =
    id === "custom"
      ? config.customBaseUrl
      : config.deepseekBaseUrl || deepseekBase;
  const prefix = base + "\n";
  return secret.startsWith(prefix) ? secret.slice(prefix.length) : "";
}

function visionKeys(storage, env = process.env) {
  let current, expiry;
  function clear() {
    clearTimeout(expiry);
    current = null;
  }
  async function read(config) {
    if (config.provider !== "custom" || config.customBaseUrl !== openAIBase)
      throw Error("Expected official OpenAI settings.");
    const variable = activeVariable("custom", config, env);
    if (variable) return env[variable];
    const value = config.customSecret;
    if (!value) return "";
    if (current?.value === value) return current.promise;
    clear();
    const entry = { value };
    current = entry;
    entry.promise = (async () => {
      try {
        const { result } = await credentialStorage(
          storage,
          slots.custom,
        ).decryptStringAsync(Buffer.from(value, "base64"));
        if (entry !== current) throw Error("Cancelled");
        expiry = setTimeout(clear, 90000);
        expiry.unref();
        return boundKey("custom", config, result);
      } catch {
        if (entry === current) clear();
        throw Error("Could not read the OpenAI API key. Check your keychain.");
      }
    })();
    return entry.promise;
  }
  return { read, clear };
}

function validModel(id, model) {
  if (typeof model !== "string") return false;
  if (id === "deepseek") return model === defaults.deepseek;
  if (id === "studio") return studioId(model);
  if (id === "minicpm") return model === defaults.minicpm;
  if (id === "custom")
    return !!model.trim() && /^[^\p{Cc}]{1,256}$/u.test(model);
  return /^[~a-zA-Z0-9._:/-]{1,160}$/.test(model);
}
function saveConfig(config, prefs, storage, env = process.env) {
  const { provider: id, model, key, remove } = prefs;
  if (!Object.hasOwn(defaults, id)) throw Error("Unknown connection.");
  if (!validModel(id, model)) throw Error("Choose a model first.");
  if (id === "ollama" && !localModel(model))
    throw Error("Use a locally installed model.");
  if (liveModels[id] && !liveModels[id].includes(model))
    throw Error("Select a supported Gemini Live model.");
  const next = {
    ...config,
    provider: id,
    models: { ...config.models, [id]: model },
    slow: !!prefs.slow,
    shareControls:
      id !== "deepseek" && id !== "minicpm" && prefs.shareControls === true,
    localVoice:
      id === "chatgpt" && typeof prefs.localVoice === "boolean"
        ? prefs.localVoice
        : !!config.localVoice,
    speed:
      id === "chatgpt"
        ? ["priority", "ultrafast"].includes(prefs.speed)
          ? prefs.speed
          : ""
        : config.speed,
    interfaceLanguage:
      (prefs.interfaceLanguage ?? config.interfaceLanguage) === "zh-Hans"
        ? "zh-Hans"
        : "en",
    language: languageCode(prefs.language ?? config.language),
    preferences: prefs.preferences.slice(0, 3000),
    onboarded: true,
    autoListen: id !== "deepseek" && !!prefs.autoListen,
  };
  if (id === "custom") {
    next.customBaseUrl = normalizeBaseUrl(prefs.baseUrl);
    if (next.customBaseUrl === openAIBase) next.shareControls = false;
    if (config.customBaseUrl !== next.customBaseUrl) {
      delete next[slots.custom];
      if (config.customBaseUrl) next.shareControls = false;
      if (config.customBaseUrl) next.autoListen = false;
    }
  }
  if (id === "deepseek") {
    const base = normalizeBaseUrl(
      prefs.baseUrl || config.deepseekBaseUrl || deepseekBase,
    );
    const oldBase = normalizeBaseUrl(config.deepseekBaseUrl || deepseekBase);
    next.deepseekBaseUrl = base;
    if (oldBase !== base) {
      delete next[slots.deepseek];
      next.autoListen = false;
    }
  }
  if (slots[id]) {
    const slot = slots[id];
    if (remove) delete next[slot];
    if (key) {
      if (activeVariable(id, next, env))
        throw Error("The environment key is active.");
      if (id !== "vercel" && id !== "custom" && /^vck[_-]/.test(key))
        throw Error("Choose Vercel AI Gateway for this key.");
      if (id === "vercel" && /^(sk-|AIza|AQ\.|vcp_)/.test(key))
        throw Error("Use a Vercel AI Gateway API key.");
      if (id === "api" && key.startsWith("sk-or-"))
        throw Error("Choose OpenRouter for this key.");
      if (slot === "routerSecret" && !key.startsWith("sk-or-"))
        throw Error("Use an OpenRouter key beginning with sk-or-.");
      if (id === "gemini" && key.startsWith("sk-"))
        throw Error("Use a Gemini API key from Google AI Studio.");
      if (id === "api" && /^(AIza|AQ\.)/.test(key))
        throw Error("Choose Gemini Live · Google for this key.");
      if (
        !storage.isEncryptionAvailable() ||
        (typeof storage.getSelectedStorageBackend === "function" &&
          storage.getSelectedStorageBackend() === "basic_text")
      )
        throw Error(
          id === "custom"
            ? "Unlock the system key store or set both ANYDIVE_CUSTOM_BASE_URL and ANYDIVE_CUSTOM_API_KEY."
            : "Unlock the system key store or set " + variables[id] + ".",
        );
      const secret =
        id === "custom"
          ? next.customBaseUrl + "\n" + key
          : id === "deepseek"
            ? next.deepseekBaseUrl + "\n" + key
            : key;
      next[slot] = credentialStorage(storage, slot)
        .encryptString(secret)
        .toString("base64");
    }
    if (
      id !== "custom" &&
      !env[variables[id]] &&
      !next[slot] &&
      !remove &&
      prefs.requireKey !== false
    )
      throw Error("Enter your " + names[id] + " API key.");
    if (remove && !key) next.autoListen = false;
  }
  return next;
}
function codexModels(data) {
  return data
    .filter((m) => m.inputModalities?.includes("image") && !m.hidden)
    .map((m) => ({
      id: m.model,
      audio: m.inputModalities.includes("audio"),
      preferred: !!m.isDefault,
      tiers: (m.serviceTiers || [])
        .filter((t) => ["priority", "ultrafast"].includes(t.id))
        .map((t) => ({ id: t.id, name: t.name })),
    }))
    .sort(
      (a, b) =>
        Number(b.audio) - Number(a.audio) ||
        Number(b.preferred) - Number(a.preferred),
    );
}
function routerModels(data) {
  return data
    .filter(
      (m) =>
        m.architecture?.input_modalities?.includes("image") &&
        m.supported_parameters?.includes("tools") &&
        !m.id.endsWith(":batch"),
    )
    .map((m) => ({
      id: m.id,
      audio: m.architecture.input_modalities.includes("audio"),
    }))
    .sort(
      (a, b) => Number(b.audio) - Number(a.audio) || a.id.localeCompare(b.id),
    );
}
module.exports = {
  credentialStorage,
  credentialSlots,
  deepSeekVoiceKey,
  availableKey,
  modelSettings,
  credentials,
  readKey,
  safeReadKey,
  visionKeys,
  saveConfig,
  codexModels,
  routerModels,
  liveModels,
  defaults,
};
