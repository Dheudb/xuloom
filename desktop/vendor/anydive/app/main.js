const {
  app,
  BrowserWindow,
  dialog,
  globalShortcut,
  ipcMain,
  screen,
  desktopCapturer,
  session,
  powerMonitor,
  systemPreferences,
  safeStorage: electronStorage,
  clipboard,
  ClipboardItem,
  nativeImage,
  shell,
  Menu,
  Tray,
} = require("electron");
const playback = new (require("./narration-playback").NarrationPlayback)(
  (value) => ui("playback", value),
);
const narrator = new (require("./narrator").Narrator)(
  undefined,
  process.platform,
  ["darwin", "win32"].includes(process.platform)
    ? (audio, signal) => playback.play(audio, signal)
    : undefined,
);
const fs = require("node:fs");
const path = require("node:path");
const { applyEnvironment, useExistingStorage } = require("./compatibility");
applyEnvironment(process.env);
const embedded = process.argv.includes("--xuloom-anydive") && !!process.send;
const hiddenTest = embedded && process.env.XULOOM_TEST_HEADLESS === "1";
if (!embedded) useExistingStorage(app);
function tellWorkbench(message) {
  if (embedded && process.connected) process.send(message, () => {});
}
if (embedded) {
  process.once("disconnect", () => {
    if (bar && !bar.isDestroyed()) stop();
    app.quit();
  });
  process.on("message", ({ type, draft }) => {
    if (type !== "show" || !bar || bar.isDestroyed()) return;
    if (!hiddenTest) show();
    if (!draft) return tellWorkbench({ type: "opened" });
    if (busy || voice || questions.pending || live?.pilot?.pending || suspended?.pending)
      return tellWorkbench({ type: "opened", error: "请先结束 AnyDive 当前任务或语音输入" });
    ui("xuloomDraft", draft);
  });
  ipcMain.on("draftReceived", (event, accepted) => {
    if (event.sender === bar?.webContents && event.senderFrame === bar.webContents.mainFrame)
      tellWorkbench({ type: "opened", error: accepted ? "" : "AnyDive 已有草稿，请先发送或清空" });
  });
}
const { installed, refresh, launch } = require("./applications");
const { createText } = require("./documents");
const { screenFrame } = require("./screen-frame");
const { setTimeout: delay } = require("node:timers/promises");
const {
  languageCatalog,
  languageCode,
  languageInstructions,
  whisperLanguage,
} = require("./languages");
const { plan, describe } = require("./freefall/plan");
const { redact } = require("./freefall/redact");
const { thumbnail, ChangeGate } = require("./freefall/change");
const sample = (frame) => thumbnail(nativeImage, frame);
const { LocalCommands, folders } = require("./commands");
const {
  DeepSeek,
  DeepSeekVision,
  DeepSeekTransport,
  gatewayModel,
  terraModel,
} = require("./deepseek");
const routes = require("./pilot/routes");
const Live = require("./realtime");
const { Gemini } = require("./gemini");
const LocalVision = require("./local-vision");
const MiniCPM = require("./minicpm");
const { openAIBase, realtimeCredential } = require("./gateway-url");
const {
  Vercel,
  CustomGateway,
  WindowsGateway,
  WindowsVercel,
  WindowsResponses,
  OpenAIResponses,
  gatewayModels,
} = require("./vercel");
const { ready, discover, localSetup } = require("./local-services");
const { Subscription, Server } = require("./codex");
const { OpenRouter, catalog } = require("./openrouter");
const {
  availableKey,
  modelSettings,
  credentials,
  readKey,
  safeReadKey,
  visionKeys,
  saveConfig,
  codexModels,
  liveModels,
  defaults,
} = require("./providers");
const {
  permissions,
  requestMicrophone,
  requestMacDesktop,
} = require("./permissions");
const { compact, BarBounds } = require("./bar-bounds");
const { Visibility, watchActiveWindow } = require("./visibility");
const { Guard, needsReview } = require("./controls/guard");
const { platformAccess } = require("./controls/platform");
const { pointTarget } = require("./controls/map");
const {
  approve,
  patchMatches,
  reviewing,
  reviewCount,
} = require("./controls/review");
const {
  pointerMode,
  usesSmartMovement,
  Reobserve,
  actionGuard,
  inputReason,
  watchKeyboard,
  clickPause,
  watchClicks,
  movementPause,
  watchMovement,
  alignWindowsPointer,
} = require("./input-guard");
const {
  voicePreferences,
  gatewayVoiceModel,
  gatewayVoices,
  customVoiceRoute,
  deepSeekSpeechModel,
  speechModel,
  speechModels,
} = require("./speech-models");
const { language, translate } = require("./i18n");
let locale = "en";
const tr = (text, values) => translate(locale, text, values);
let visibility;
const windowsProviders = [
  "deepseek",
  "custom",
  "api",
  "gemini",
  "routerlive",
  "openrouter",
  "vercel",
];
const supported = (id) => !windows || windowsProviders.includes(id);
const provider = () => {
  const id = config.provider || availableKey(config);
  return windows ? (supported(id) ? id : "deepseek") : id || "chatgpt";
};
let auth;
async function account(login) {
  auth?.close("Sign-in cancelled.");
  const client = (auth = new Server());
  try {
    const list = async () =>
      codexModels((await client.request("model/list")).data);
    if (await client.account()) return await list();
    if (!login) return [];
    const { authUrl, loginId } = await client.request("account/login/start", {
      type: "chatgpt",
    });
    const url = new URL(authUrl);
    if (url.origin !== "https://auth.openai.com")
      throw Error("Unexpected sign-in location.");
    await new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(Error("Sign-in timed out. Try again.")),
        180000,
      );
      client.onError = (message) => {
        clearTimeout(timer);
        reject(Error(message));
      };
      client.onEvent = ({ method, params }) => {
        if (method !== "account/login/completed" || params.loginId !== loginId)
          return;
        clearTimeout(timer);
        if (params.success) resolve(true);
        else reject(Error("Sign-in was cancelled."));
      };
      shell.openExternal(authUrl).catch((e) => {
        clearTimeout(timer);
        reject(e);
      });
    });
    return await list();
  } finally {
    client.close();
    if (auth === client) auth = null;
  }
}
if (process.platform !== "win32")
  ipcMain.handle("account", (_, login) => account(login));
const { Capture } = require("./pilot/capture");
const {
  options: pilotOptions,
  summary,
  clearStats,
} = require("./pilot/session");
const { destructive } = require("./pilot/dsl");
const shortcuts = new LocalCommands();
const linux = process.platform === "linux";
const driver = linux ? require("./linux").linux() : require("./native");
if (driver.hypr) app.commandLine.appendSwitch("ozone-platform", "x11");
const { ControlHistory } = require("./control-history");
let journal, conversation;
const {
  Conversation,
  options: memoryOptions,
} = require("./pilot/conversation");
const idleClientMs = 90000;
const memoryFile = () =>
  path.join(app.getPath("userData"), "pilot-conversation.bin");
function memorySettings() {
  const settings = memoryOptions(config.conversation);
  if (config.recordHistory === false) settings.restore = false;
  return settings;
}
function clearConversation() {
  if (conversation) conversation.clear();
  else if (mac) {
    for (const file of [memoryFile(), memoryFile() + ".tmp"])
      try {
        fs.rmSync(file, { force: true });
      } catch {
        console.warn("Could not remove conversation cache");
      }
  }
}
function conversationFor(key) {
  const scope = require("node:crypto")
    .createHash("sha256")
    .update(JSON.stringify([visualRoute(), key || ""]))
    .digest("hex");
  if (conversation?.scope !== scope) {
    conversation?.clear();
    conversation = new Conversation({
      scope,
      settings: memorySettings(),
      file: memoryFile(),
      storage: safeStorage.scoped?.("conversation") ?? safeStorage,
    });
  }
  return conversation;
}
const mac = process.platform === "darwin";
const windows = process.platform === "win32";
const appTitle = "AnyDive";
const supportsPilot = mac || windows;
const {
  WindowScope,
  WindowCapture,
  validateScope,
} = require("./windows/scope");
const scope = windows ? new WindowScope(screen, desktopCapturer) : null;
const scoped = () => !!scope?.target;
let bar,
  overlay,
  tray,
  taskStatus,
  live,
  dictation,
  voice = false,
  busy = false,
  epoch = 0,
  previous,
  escapeTime = 0,
  escapeTimer,
  idleTimer,
  clearMarks,
  stopActiveWatch;
let config = {},
  configPath,
  shortcut;
const ui = (name, data) =>
  bar && !bar.isDestroyed() && bar.webContents.send("ui", name, data);
const status = (text) => ui("status", text);
let questionId = 0;
const questions = new (require("./questions").Questions)((prompt) => {
  ui("question", prompt ? { ...prompt, id: ++questionId } : null);
  if (prompt) {
    visibility?.restore();
    status("");
    taskStatus?.conversation("Waiting for reply");
  }
});
const speechTurn = new (require("./speech-turn").SpeechTurn)(
  narrator,
  playback,
  (speaking) => {
    ui("narrating", speaking);
    if (speaking) taskStatus?.conversation("Speaking");
    else if (questions.pending) taskStatus?.conversation("Waiting for reply");
    else if (!busy) taskStatus?.finish(voice, !!live?.pilot?.pending);
  },
);
function readReply(text) {
  if (
    !supportsPilot ||
    !voice ||
    !dictation ||
    !config.speakReplies ||
    dictation.active ||
    dictation.group
  )
    return;
  void speechTurn
    .say(
      text,
      config.speechRate ?? 1,
      config.appleSpeech ? config.appleLocale : config.language,
    )
    .catch(() => {
      if (voice) ui("speechError", tr("Speech playback failed."));
    });
}
async function askUser(value, signal) {
  const reply = questions.ask(value, signal);
  if (signal.aborted) return reply;
  // Keep option labels off the audio track so a short spoken choice is unambiguous.
  readReply(value.question);
  return reply;
}
async function answerQuestion(input) {
  const pending = questions.pending;
  if (!pending) return;
  speechTurn.stop();
  if (
    /^(?:停|暂停|停一下|取消|停止|停止任务|取消任务|pause|cancel|stop|cancel task)[.。!！?？]*$/iu.test(
      input.trim(),
    )
  )
    return stop();
  try {
    if (scoped()) await activateScope(epoch);
    else await release();
  } catch (e) {
    if (questions.pending === pending && !pauseWindowsTask(e.message))
      stop(e.message);
    return;
  }
  if (questions.pending !== pending) return;
  taskStatus?.start();
  questions.answer(input);
}
ipcMain.on("narrationState", (event, value) => {
  if (
    supportsPilot &&
    event.sender === bar?.webContents &&
    event.senderFrame === bar.webContents.mainFrame
  )
    playback.receive(value);
});

const primary = () => screen.getPrimaryDisplay();
const accounts = require("./pilot/accounts");
let otherVisionKey = "",
  customVoiceKey = "",
  sessionKey = "",
  deepSeekSpeechKey = "",
  gatewaySpeechKey = "";
const officialOpenAI = () =>
  provider() === "custom" && config.customBaseUrl === openAIBase;
const safeStorage =
  mac && app.isPackaged
    ? require("./mac-vault").createVault(electronStorage)
    : electronStorage;
const keys = visionKeys(safeStorage);
const windowsGateway = () =>
  windows && provider() === "custom" && !officialOpenAI();
function speechSource(prefs) {
  if (supportsPilot && prefs.provider === "deepseek") return "deepseekVoice";
  return prefs.provider === "custom"
    ? realtimeCredential(
        process.platform,
        prefs.customBaseUrl,
        credentials(prefs).api,
      )
    : null;
}
function configuredSpeech(prefs) {
  const voice = voicePreferences(prefs);
  if (supportsPilot && prefs.provider === "deepseek") {
    voice.realtimeSpeech = prefs.deepseekRealtime === true;
    voice.speechModel =
      mac && prefs.appleSpeech
        ? "Apple Speech"
        : deepSeekSpeechModel(prefs.deepseekSpeechModel ?? voice.speechModel);
  }
  if (
    windows &&
    prefs.provider !== "deepseek" &&
    !prefs.speechModel &&
    !prefs.qwen
  )
    voice.speechModel = speechModel(prefs.models?.api);
  return voice;
}
function preloadKey() {
  if (usingPilot() && officialOpenAI()) void keys.read(config).catch(() => {});
}
const activeVision = () => routes.currentVision(config);
const pilotProfile = () => supportsPilot && provider() === "deepseek";
const gatewayTask = () => pilotProfile() && activeVision().host === "gateway";
const selectedGatewayModel = () =>
  gatewayTask()
    ? activeVision().model
    : config.deepseekGatewayModel || gatewayModel;
function directEnvironment(r) {
  return (
    r.host === "direct" &&
    r.base === routes.presets.direct.base &&
    !!process.env.DEEPSEEK_API_KEY
  );
}
function visionKey(r, entered) {
  if (r.host === "ollama") return "";
  if (!mac) {
    if (r.host === "direct") {
      const configuredBase =
        config.deepseekBaseUrl || routes.presets.direct.base;
      const sameBase = r.base === configuredBase;
      return (
        (sameBase && safeReadKey("deepseek", config, safeStorage)) ||
        entered ||
        (sameBase && sessionKey) ||
        ""
      );
    }
    if (r.host === "gateway") return entered || gatewaySpeechKey;
    return (
      entered ||
      (pilotProfile() && routes.sameEndpoint(activeVision(), r)
        ? otherVisionKey
        : "")
    );
  }
  if (directEnvironment(r)) return process.env.DEEPSEEK_API_KEY;
  if (entered) return entered;
  if (pilotProfile() && routes.sameEndpoint(activeVision(), r)) {
    const current = r.host === "direct" ? sessionKey : otherVisionKey;
    if (current) return current;
  }
  const saved = accounts.get(config, accounts.vision(r), safeStorage);
  if (
    !saved &&
    r.host === "direct" &&
    r.base === (config.deepseekBaseUrl || routes.presets.direct.base)
  )
    return safeReadKey("deepseek", config, safeStorage, {}) || "";
  return saved;
}
function voiceCredential(target, entered) {
  if (!mac && !entered) {
    if (target?.host === "gateway") return gatewaySpeechKey;
    if (target?.host === "compatible")
      return target.base === config.customPilotVoice?.base
        ? customVoiceKey
        : "";
    return deepSeekSpeechKey;
  }
  if (entered || !target) return entered || "";
  if (
    pilotProfile() &&
    accounts.id(target) === accounts.id(accounts.currentVoice(config))
  ) {
    const current =
      target.host === "gateway"
        ? gatewaySpeechKey
        : target.host === "compatible"
          ? customVoiceKey
          : deepSeekSpeechKey;
    if (current) return current;
  }
  return accounts.get(config, target, safeStorage);
}
function officialVoiceKey(entered) {
  return require("./providers").deepSeekVoiceKey(
    config,
    safeStorage,
    voiceCredential(accounts.voice("official"), entered),
  );
}
function customCredential(route, entered) {
  return voiceCredential(accounts.voice("compatible", null, route), entered);
}
function restorePilotKeys() {
  if (!mac || !pilotProfile()) return;
  const restore = (t) => {
    try {
      return accounts.get(config, t, safeStorage);
    } catch {
      console.warn("Saved Pilot credential unavailable");
      return "";
    }
  };
  const r = activeVision(),
    s = accounts.currentVoice(config);
  if (r.host === "direct")
    sessionKey = directEnvironment(r)
      ? process.env.DEEPSEEK_API_KEY
      : restore(accounts.vision(r)) ||
        safeReadKey("deepseek", config, safeStorage, {});
  else otherVisionKey = restore(accounts.vision(r));
  if (s?.host === "compatible") customVoiceKey = restore(s);
  if (s?.host === "official") deepSeekSpeechKey = restore(s);
  if (s?.host === "gateway") gatewaySpeechKey = restore(s);
}
const visionProvider = () =>
  officialOpenAI()
    ? "OpenAI"
    : windowsGateway()
      ? "Custom gateway"
      : provider() === "deepseek"
        ? supportsPilot
          ? routes.recipient(activeVision())
          : "DeepSeek"
        : null;
// On Windows the target determines what a visual task captures.
// Other platforms retain their per-provider opt-in.
const visionEnabled = () => {
  const recipient = visionProvider();
  return !!recipient && (windows || config.autoVisionProvider === recipient);
};
const visualInput = () => windows || scoped() || visionEnabled();
const autonomous = () => pointerMode(config.pointerMode) === "autonomous";
// Unlike epoch (explicit cancellation), a new display revision only invalidates
// the coordinates of a frame. The next model turn keeps the original task.
let displayRevision = 0;
const usingPilot = () =>
  supportsPilot &&
  (provider() === "custom" || (supportsPilot && provider() === "deepseek")) &&
  visionEnabled();
function visionSettings() {
  const enabled = windows || visionEnabled();
  return {
    visionProvider: visionProvider(),
    visionEnabled: enabled,
    autoInput: enabled,
  };
}
if (!windows)
  ipcMain.handle("vision", async (event, enable) => {
    const recipient = visionProvider();
    if (
      !bar ||
      bar.isDestroyed() ||
      event.sender !== bar.webContents ||
      event.senderFrame !== bar.webContents.mainFrame ||
      !recipient ||
      typeof enable !== "boolean" ||
      busy ||
      reviewing()
    )
      throw Error("Unavailable");
    if (enable && pilotProfile() && activeVision().host === "ollama") {
      await routes.checkLocal(activeVision(), true);
      if (recipient !== visionProvider() || busy || reviewing())
        throw Error("Unavailable");
    }
    stop();
    const next = {
      ...config,
      autoVisionProvider: enable ? recipient : null,
    };
    fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
    config = next;
    preloadKey();
    return visionSettings();
  });
function checkBarSender(event) {
  if (
    !bar ||
    bar.isDestroyed() ||
    event.sender !== bar.webContents ||
    event.senderFrame !== bar.webContents.mainFrame
  )
    throw Error("Unavailable");
}
function checkBar(event) {
  checkBarSender(event);
  if (busy || voice || reviewing()) throw Error("Unavailable");
}
if (windows) {
  ipcMain.handle("windows:list", (event) => {
    checkBar(event);
    return scope.list();
  });
  ipcMain.handle("windows:select", (event, id) => {
    checkBar(event);
    // Never discard a suspended task or transfer its context across windows.
    if (live?.pilot?.pending || suspended?.pending || questions.pending)
      throw Error(tr("Paused · Resume or add instructions"));
    const selected = scope.select(id);
    stop();
    return selected;
  });
}
const apiKey = () =>
  provider() === "deepseek"
    ? pilotProfile()
      ? visionKey(activeVision())
      : process.env.DEEPSEEK_API_KEY || sessionKey
    : safeReadKey(provider(), config, safeStorage);
const guard = new Guard({
  access: platformAccess(),
  bounds: () => {
    if (
      driver.hypr ||
      (mac && !systemPreferences.isTrustedAccessibilityClient(false))
    )
      return null;
    const display = primary();
    if (mac) return display.bounds;
    if (linux && display.scaleFactor !== 1) return null;
    return linux
      ? display.bounds
      : screen.dipToScreenRect(null, display.bounds);
  },
  showLabel: mark,
  sample,
  read: () => media("frame"),
  approve: (proposal) => approve(proposal, tr, locale),
  patchMatches,
});
function openGuide(name) {
  const root = embedded ? path.dirname(__dirname) : app.isPackaged ? process.resourcesPath : app.getAppPath();
  return shell.openPath(path.join(root, "docs", name));
}
function permissionState() {
  const state = permissions(process.platform, systemPreferences, driver.hypr);
  // A non-interactive session may still provide thumbnails. Check desktop input separately.
  if (windows && !driver.inputAvailable()) {
    state.input = "restricted";
    state.detail =
      "Windows desktop input is unavailable. Return to the desktop and try again.";
  }
  return state;
}
ipcMain.handle("pointerMode", (_, mode) => {
  if (mode !== pointerMode(mode)) throw Error("Unknown pointer tolerance.");
  const next = { ...config, pointerMode: mode };
  fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
  config = next;
});
const previewing = () => !windows && config.dryRun !== false;
ipcMain.handle("interfaceLanguage", (_, value) => {
  if (value !== "en" && value !== "zh-Hans")
    throw Error("Unsupported interface language.");
  const next = { ...config, interfaceLanguage: value };
  fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
  config = next;
  if (locale !== value) {
    locale = value;
    updateTrayMenu();
  }
});
if (!windows)
  ipcMain.handle("dryRun", (event, enabled) => {
    checkBarSender(event);
    if (typeof enabled !== "boolean")
      throw Error("Invalid preview preference.");
    stop();
    const next = { ...config, dryRun: enabled };
    fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
    config = next;
  });
const replyControl = () =>
  Boolean(
    supportsPilot &&
    speechSource(config) &&
    configuredSpeech(config).realtimeSpeech,
  );
function setTaskStatus(enabled) {
  if (!supportsPilot || typeof enabled !== "boolean")
    throw Error("Unavailable");
  const next = { ...config, showTaskStatus: enabled };
  fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
  config = next;
  taskStatus.enabled = enabled;
  taskStatus.refresh();
  ui("taskStatus", enabled);
  return enabled;
}
ipcMain.handle("taskStatus", (event, enabled) => {
  checkBarSender(event);
  const result = setTaskStatus(enabled);
  updateTrayMenu();
  return result;
});
ipcMain.handle("replyAudio", (event, enabled) => {
  checkBarSender(event);
  if (!replyControl() || typeof enabled !== "boolean")
    throw Error("Unavailable");
  if (!enabled) speechTurn.stop();
  const next = { ...config, speakReplies: enabled };
  fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
  config = next;
  return enabled;
});
let startupAccess = mac && process.argv.includes("--request-desktop-access");
ipcMain.handle("history", (event, operation) => {
  checkBar(event);
  if (!journal) throw Error("Unavailable");
  if (operation === "cache" || operation === "clear") {
    // Close even a warmed client, including its model memory, screenshots and response chain.
    stop();
    clearStats();
    clearConversation();
    journal.forget();
    if (operation === "clear") journal.clear();
  }
  if (typeof operation === "boolean") {
    const next = {
      ...config,
      recordHistory: operation,
      ...(!operation && {
        conversation: { ...memorySettings(), restore: false },
      }),
    };
    fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
    config = next;
    if (!operation) journal.forget();
    journal.enabled = operation;
    if (!operation) {
      if (conversation) conversation.configure(memorySettings());
      else clearConversation();
    }
  }
  if (operation?.memory) {
    const { minutes, summarize, restore } = operation.memory;
    if (
      ![30, 60].includes(minutes) ||
      typeof summarize !== "boolean" ||
      typeof restore !== "boolean" ||
      (restore && (!journal.enabled || !journal.durable))
    )
      throw Error("Unavailable");
    const next = { ...config, conversation: { minutes, summarize, restore } };
    fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
    config = next;
    if (conversation) conversation.configure(memorySettings());
    else if (!restore) clearConversation();
  }
  return {
    ...journal.snapshot(),
    memory: conversation?.info() ?? memorySettings(),
  };
});
function settings() {
  const creds = credentials(config);
  const speech = configuredSpeech(config);
  return {
    showTaskStatus: config.showTaskStatus !== false,
    appleSpeech: mac && config.appleSpeech === true,
    appleLocale: config.appleLocale || "auto",
    speechRate: require("./mac-narration").speechRate(config.speechRate ?? 1),
    earlyVoice: mac && config.earlyVoice !== false,
    version: app.getVersion(),
    selectedWindow: scope?.target?.name || "",
    dryRun: previewing(),
    ...visionSettings(),
    pilot: pilotOptions(config.pilot),
    performance: summary(),
    provider: provider(),
    windowsProviders: windows ? windowsProviders : undefined,
    locale,
    fallbackProvider: availableKey(config) || "gemini",
    defaults,
    models: modelSettings(config),
    liveModels,
    credentials: {
      ...creds,
      deepseek: {
        ...creds.deepseek,
        available:
          !!safeReadKey("deepseek", config, safeStorage) ||
          !!(
            mac &&
            pilotProfile() &&
            activeVision().host === "direct" &&
            sessionKey
          ),
        ...(mac && { officialEnv: !!process.env.DEEPSEEK_API_KEY }),
      },
    },
    speechModels,
    pilotPresets: routes.presets,
    pilotLines: routes.lines,
    pilotVision: activeVision(),
    gatewayLine: config.gatewayLine || "cdn",
    pilotKeyReady: !!otherVisionKey,
    pilotAccounts: mac ? accounts.metadata(config) : [],
    localKeysUnavailable:
      mac &&
      app.isPackaged &&
      (!safeStorage.isEncryptionAvailable() ||
        accounts.hasLegacyKeys(config, safeStorage)),
    customPilotVoice: config.customPilotVoice,
    customVoiceReady: !!customVoiceKey,
    gatewayVoices,
    gatewayVoiceModel,
    gatewayVoiceReady: Boolean(gatewaySpeechKey),
    deepseekGateway: gatewayTask(),
    gatewayTaskModel: selectedGatewayModel(),
    gatewayModel,
    terraModel,
    deepseekSpeechModel: deepSeekSpeechModel(
      config.deepseekSpeechModel ?? config.speechModel,
    ),
    officialSpeechModel: voicePreferences(config).speechModel,
    deepseekRealtime: config.deepseekRealtime === true,
    deepseekVoiceReady: !!(
      deepSeekSpeechKey ||
      creds.api.env ||
      creds.api.saved ||
      (config.customBaseUrl === openAIBase &&
        (creds.custom.env || creds.custom.saved))
    ),
    ...speech,
    replyControl: replyControl(),
    speakReplies: config.speakReplies === true,
    customBaseUrl: config.customBaseUrl || "",
    language: languageCode(config.language),
    languages: languageCatalog(),
    preferences: config.preferences || "",
    slow: !!config.slow,
    shareControls: !windows && config.shareControls === true,
    pointerMode: pointerMode(config.pointerMode),
    speed: config.speed || "",
    shortcut,
    autoListen:
      !embedded && !(windows && ["custom", "vercel", "deepseek"].includes(provider())) &&
      !!config.autoListen &&
      !(speechSource(config) && speech.realtimeSpeech),
    localVoice: !!config.localVoice,
    onboarded:
      !!config.onboarded && supported(config.provider || availableKey(config)),
    platform: process.platform,
    hypr: !!driver.hypr,
    permissions: permissionState(),
    startupAccess,
  };
}
ipcMain.handle("gatewayModels", async (_, id) => {
  const [models, speech] = await Promise.all([
    id === "vercel" ? gatewayModels().catch(() => []) : [],
    windows
      ? false
      : ready("whisper").then(
          () => true,
          () => false,
        ),
  ]);
  return { models, speech };
});
let routerList;
ipcMain.handle("routerModels", async () => {
  routerList = await catalog();
  return routerList;
});
const openMicrophone = () =>
  shell.openExternal(
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
  );
ipcMain.handle("permissions", async (event, action) => {
  if (
    action &&
    (!bar ||
      bar.isDestroyed() ||
      event.sender !== bar.webContents ||
      event.senderFrame !== bar.webContents.mainFrame)
  )
    throw Error("Invalid permission request.");
  if (mac && ["input", "screen", "desktop"].includes(action)) {
    await requestMacDesktop(
      action,
      systemPreferences,
      driver.requestScreen,
      (url) => shell.openExternal(url),
    );
  }
  if (action === "mic" && mac)
    await requestMicrophone(systemPreferences, openMicrophone);
  if (action === "help" && linux) openGuide("linux.md");
  return permissionState();
});
ipcMain.handle("testScreen", async () => {
  if (driver.hypr) {
    const output = await driver.monitor();
    if (!(await driver.screenshot(output.name)).length)
      throw Error("No screen image from grim.");
    return true;
  }
  return false;
});
const layout = new BarBounds();
let showingSettings = false,
  barMode;
function position(height) {
  bar.setBounds(
    layout.place(primary().workArea, null, height, showingSettings, barMode),
  );
}
function show() {
  if (!bar || bar.isDestroyed()) return;
  if (visibility) visibility.parked = false;
  if (!questions.pending && (!busy || !autonomous())) dictation?.invalidate();
  if (
    !questions.pending &&
    busy &&
    live?.pilot &&
    !autonomous() &&
    !(windows && monitor)
  ) {
    live.interrupt();
    finish(tr("Paused · Add instructions or resume"));
  }
  const opening = windows && !bar.isVisible();
  if (!bar.isFocused()) previous = driver.active?.();
  bar.show();
  bar.focus();
  ui("focus", opening);
}
async function release() {
  if (!bar || bar.isDestroyed() || !bar.isFocused()) return;
  if (driver.hypr) {
    await driver.release();
    return;
  }
  if (linux) {
    bar.hide();
    bar.showInactive();
    return;
  }
  bar.blur();
  if (!scoped() && previous) driver.focus?.(previous);
  if (windows) clearStaleBarFocus();
}
function clearStaleBarFocus() {
  // On Windows Chromium can retain local focus after the foreground HWND
  // changes. Clear that stale focus before arming the takeover checks.
  if (bar.isFocused() && bar.isVisible()) {
    bar.hide();
    bar.showInactive();
  }
}
async function activateScope(token) {
  await scope.activate();
  if (token === epoch) clearStaleBarFocus();
}
function pauseWindowsTask(message) {
  if (!windows || !live?.pilot?.pending) return false;
  dictation?.invalidate();
  live.interrupt();
  finish(message);
  return true;
}
function hideBar() {
  if (!windows) stop();
  else if (voice) stop("", true);
  else if (!live?.pilot && !suspended) stop();
  else if (busy && !pauseWindowsTask(tr("Paused · Resume or add instructions")))
    stop();
  if (!bar.isDestroyed()) bar.hide();
}
function watchEscape() {
  if (!globalShortcut.isRegistered("Escape"))
    globalShortcut.register("Escape", () => {
      const now = Date.now();
      if (now - escapeTime < 1000) {
        stop();
        bar.hide();
      } else {
        if (live?.pilot || dictation) {
          dictation?.invalidate();
          live.interrupt();
          finish(tr("Paused · Esc again to close"));
        } else stop();
        watchEscape();
        clearTimeout(escapeTimer);
        escapeTimer = setTimeout(() => {
          if (!busy && !voice) globalShortcut.unregister("Escape");
        }, 1050);
        status(tr("Paused · Esc again to close"));
      }
      escapeTime = now;
    });
}
function cancel() {
  questions.cancel();
  speechTurn.stop();
  guard.reset();
  disarm();
  epoch++;
  ui("cancel");
  if (overlay && !overlay.isDestroyed()) {
    overlay.hide();
    overlay.webContents.send("clear");
  }
}
let suspended;
function clearIdleTaskTimer() {
  clearTimeout(idleTimer);
  idleTimer = null;
}
function stop(message = "", settings = false) {
  driver.endKeyboardWatch?.();
  suspended =
    windows && settings
      ? (live?.pilot?.suspendedTask(true) ?? suspended)
      : null;
  journal?.finish(message ? "failed" : "interrupted", message);
  dictation?.close();
  dictation = null;
  keys.clear();
  shortcuts.reset();
  clearTimeout(idleTimer);
  clearTimeout(escapeTimer);
  cancel();
  live?.close();
  live = null;
  speechTurn.clear();
  voice = busy = false;
  taskStatus?.finish();
  visibility?.restore();
  tray?.setToolTip(appTitle);
  globalShortcut.unregister("Escape");
  ui("reset");
  if (windows) ui("resumable", !!suspended?.pending);
  if (suspended?.pending) {
    message = tr("Paused · Resume or add instructions");
    clearIdleTaskTimer();
  }
  status(message);
}
function updateTrayMenu() {
  if (!tray) return;
  taskStatus?.render();
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: tr("Show AnyDive"), click: show },
      ...(supportsPilot
        ? [
            {
              label: tr(
                windows
                  ? "Show task status in tray"
                  : "Show task status in menu bar",
              ),
              type: "checkbox",
              checked: config.showTaskStatus !== false,
              click: (item) => {
                try {
                  setTaskStatus(item.checked);
                } catch {
                  item.checked = config.showTaskStatus !== false;
                  ui("status", tr("Could not save settings."));
                }
              },
            },
          ]
        : []),
      ...(mac
        ? [
            {
              label: tr("Desktop permissions…"),
              click: () => {
                show();
                ui("desktopPermissions");
              },
            },
          ]
        : []),
      { label: tr("Stop"), click: () => stop() },
      { type: "separator" },
      { label: tr("Quit AnyDive"), click: () => app.quit() },
    ]),
  );
}
function listeningTip() {
  return liveModels[provider()] || provider() === "minicpm"
    ? tr("AnyDive · Sharing screen and microphone")
    : tr("AnyDive · Listening");
}
function finish(message, reportResult = false) {
  driver.endKeyboardWatch?.();
  if (guard.unverified)
    message = tr("No visible change. Check the result before continuing.");
  const last = journal?.current?.events.at(-1)?.state;
  if (reportResult && message && !guard.unverified && !live?.pilot?.pending && !["rejected", "preview", "failed", "interrupted"].includes(last))
    tellWorkbench({ type: "result", text: String(message) });
  journal?.finish(
    guard.unverified
      ? "unverified"
      : ["rejected", "preview", "failed", "interrupted"].includes(last)
        ? last
        : live?.pilot?.pending
          ? "paused"
          : "done",
    message,
  );
  guard.reset();
  visibility?.restore();
  tray?.setToolTip(voice ? listeningTip() : appTitle);
  disarm();
  busy = false;
  taskStatus?.finish(voice, !!live?.pilot?.pending);
  status(message);
  if (windows) ui("resumable", !!live?.pilot?.pending);
  ui("busy", false);
  if (!voice) {
    globalShortcut.unregister("Escape");
    ui("release");
    clearIdleTaskTimer();
    if (mac)
      idleTimer = setTimeout(() => {
        live?.close();
        live = null;
        taskStatus?.finish();
      }, idleClientMs);
  }
}
const cursor = () =>
  driver.hypr ? driver.cursor() : screen.getCursorScreenPoint();
// Chromium can retain local focus when another Windows app has the foreground.
// Use the same check when yielding to the user and when clearing a click target.
function barFocused() {
  if (windows)
    return driver.isForeground(bar.getNativeWindowHandle()) ?? bar.isFocused();
  return bar.isFocused();
}
const takeover = () =>
  inputReason(driver, (windows || !autonomous()) && barFocused());
let monitor, waitingInput;
// During inference the bar owns its own keystrokes. Once the user has
// focused it, never let a late plan run against another foreground window.
function editingCommand() {
  if (!windows || !live?.pilot || !waitingInput) return false;
  if (bar.isVisible() && barFocused()) waitingInput.editing = true;
  return !!waitingInput.editing;
}
function holdingForCommand() {
  return editingCommand() || !!waitingInput?.movementAt;
}
function disarm() {
  clearInterval(monitor);
  monitor = null;
  const input = waitingInput;
  waitingInput = null;
  return input;
}
function arm() {
  disarm();
  // A click may have temporarily moved the bar out of the way. Make the
  // next thinking turn visible without taking focus from the target.
  if (windows && live?.pilot) visibility?.restore();
  const mode = pointerMode(config.pointerMode);
  const moved = watchMovement(mode);
  // Carry the same click baseline into execution, even if the reply
  // arrives before the first timer tick.
  const clicks = watchClicks(driver);
  const keyboard = mac && usingPilot() ? watchKeyboard(driver) : undefined;
  waitingInput = {
    keyboard,
    motion: usesSmartMovement(mode) ? moved : undefined,
    clicks,
  };
  if (usesSmartMovement(mode) && !driver.hypr) moved(cursor());
  const armed = performance.now();
  let reading = false;
  const id = (monitor = setInterval(
    async () => {
      if (reading) return;
      reading = true;
      let current;
      try {
        current = await cursor();
      } catch (e) {
        if (id === monitor && !pauseWindowsTask(e.message)) stop(e.message);
        return;
      } finally {
        reading = false;
      }
      if (id !== monitor) return;
      if (bar.isDestroyed()) return disarm();
      if (editingCommand()) {
        if (bar.isVisible() && barFocused()) return;
        dictation?.invalidate();
        live.interrupt();
        finish(tr("Paused · Add instructions or resume"));
        return;
      }
      if (scoped()) {
        try {
          scope.check();
        } catch (e) {
          if (!pauseWindowsTask(tr(e.message))) stop(tr(e.message));
          return;
        }
      }
      // Keep the original first input check clear of the submit keystroke.
      let reason =
        (clicks?.changed() && clickPause) ||
        keyboard?.() ||
        (performance.now() - armed >= 40 && takeover());
      if (!reason && (waitingInput.movementAt || moved(current))) {
        // A move toward the bar looks like desktop takeover before focus
        // arrives. Block dispatch immediately, give focus a moment to catch up.
        if (windows && live?.pilot) {
          waitingInput.movementAt ??= performance.now();
          if (performance.now() - waitingInput.movementAt < 450) return;
        }
        reason = movementPause;
      }
      if (reason) {
        dictation?.invalidate();
        live?.interrupt();
        finish(tr(reason));
      }
    },
    driver.hypr ? 140 : usesSmartMovement(mode) ? 24 : 45,
  ));
}
let requestId = 0;
const requests = new Map();
ipcMain.on("result", (_, id, value, error) => requests.get(id)?.(value, error));
async function media(kind, arg) {
  if (scoped()) {
    if (kind !== "frame") throw Error("Unavailable in window mode.");
    const image = await scope.image();
    return "data:image/jpeg;base64," + image.toJPEG(88).toString("base64");
  }
  if (mac && (!voice || officialOpenAI()) && kind === "frame") {
    if (systemPreferences.getMediaAccessStatus("screen") !== "granted")
      throw Error("Allow screen recording for AnyDive in System Settings.");
    return screenFrame(desktopCapturer, primary());
  }
  if (driver.hypr && kind !== "record") {
    const output = await driver.monitor();
    let img = nativeImage.createFromBuffer(
      await driver.screenshot(output.name),
    );
    if (img.isEmpty()) throw Error("No screen image from grim.");
    const { width, height } = img.getSize();
    if (kind === "crop") {
      const x = Math.floor((width * arg.x) / 1000),
        y = Math.floor((height * arg.y) / 1000);
      return img
        .crop({
          x,
          y,
          width: Math.max(1, Math.floor((width * arg.w) / 1000)),
          height: Math.max(1, Math.floor((height * arg.h) / 1000)),
        })
        .toDataURL();
    }
    if (Math.max(width, height) > 1440)
      img = img.resize(width >= height ? { width: 1440 } : { height: 1440 });
    return "data:image/jpeg;base64," + img.toJPEG(78).toString("base64");
  }
  return new Promise((resolve, reject) => {
    const id = ++requestId;
    const timer = setTimeout(
      () => requests.get(id)?.(null, "Screen capture timed out."),
      25000,
    );
    requests.set(id, (value, error) => {
      clearTimeout(timer);
      requests.delete(id);
      if (error) reject(Error(error));
      else resolve(value);
    });
    ui("media", { id, kind, arg });
  });
}
function mark(s, bounds = scope?.target?.bounds || primary().bounds) {
  if (!overlay || overlay.isDestroyed()) return;
  if (s.action === "clear") {
    overlay.hide();
    overlay.webContents.send("clear");
    return;
  }
  if (
    !overlay.isVisible() ||
    overlay.getBounds().x !== bounds.x ||
    overlay.getBounds().y !== bounds.y ||
    overlay.getBounds().width !== bounds.width ||
    overlay.getBounds().height !== bounds.height
  ) {
    overlay.webContents.send("clear");
    overlay.setBounds(bounds);
  }
  overlay.showInactive();
  overlay.webContents.send("mark", s);
  clearTimeout(clearMarks);
  clearMarks = setTimeout(() => {
    if (!overlay.isDestroyed()) {
      overlay.hide();
      overlay.webContents.send("clear");
    }
  }, 7000);
}
async function openProgram(name, document) {
  if (folders.includes(name)) {
    const error = await shell.openPath(app.getPath(name));
    if (error) throw Error("Could not open the " + name + " folder.");
    return;
  }
  await launch(installed.require(name), document);
}
let executing;
async function act(
  steps,
  localOnly = false,
  fromProvider = false,
  metrics,
  revision,
) {
  if (executing === epoch || reviewing())
    throw Error("Paused · Another action is pending.");
  if (windows) {
    require("./vision-desktop").validate(steps);
    require("./windows/visual").validateWindows(steps);
    localOnly = false;
  }
  const token = (executing = epoch);
  const progress = { completed: 0 };
  const taskRow = journal?.current;
  const startTime = performance.now();
  const preview = previewing();
  try {
    if (revision !== undefined && revision !== displayRevision)
      throw new Reobserve();
    if (scoped()) validateScope(steps);
    const batch = plan(steps, {
      local: localOnly,
      visual: visualInput() && !localOnly,
      autoInput: visualInput(),
      dryRun: previewing(),
      tr,
    });
    if (batch.marks) {
      if (fromProvider) stop(batch.message);
      for (const marker of batch.marks) mark(marker);
      return batch.message;
    }
    if (steps.some((s) => s.action === "create_text")) {
      const started = performance.now();
      disarm();
      const { response } = await dialog.showMessageBox(
        ...(bar.isVisible() ? [bar] : []),
        {
          type: "question",
          message: tr("Review desktop actions"),
          detail: steps
            .map((s, i) => i + 1 + ". " + describe(s, tr))
            .join("\n"),
          buttons: [tr("Cancel"), tr("Allow once")],
          cancelId: 0,
          defaultId: 0,
        },
      );
      if (metrics) metrics.review += performance.now() - started;
      if (token !== epoch || response !== 1) throw Error("Action cancelled");
      await release();
      if (token !== epoch) throw Error("Cancelled");
    }
    return await execute(steps, batch.direct, metrics, revision, progress);
  } catch (error) {
    if (error instanceof Reobserve && revision !== undefined && token === epoch)
      return (
        error.message +
        " Completed steps: " +
        progress.completed +
        "/" +
        steps.length +
        (progress.partial
          ? ", characters entered in next step: " + progress.partial
          : "")
      );
    throw error;
  } finally {
    if (taskRow)
      journal.event(taskRow, {
        state: preview
          ? "preview"
          : progress.completed === steps.length
            ? "executed"
            : "interrupted",
        completed: progress.completed,
        requested: steps.length,
        commands: steps.map((s) => s.action).join("\n"),
        elapsed: Math.round(performance.now() - startTime),
      });
    if (executing === token) executing = undefined;
  }
}
async function execute(steps, localOnly, metrics, revision, progress) {
  const { motion, clicks = watchClicks(driver) } = disarm() ?? {};
  if (!localOnly) shortcuts.reset();
  const token = epoch;
  const bounds = scoped()
    ? scope.check()
    : driver.hypr
      ? await driver.monitor()
      : primary().bounds;
  const mode = pointerMode(config.pointerMode);
  let document;
  let postedFrom,
    last = motion?.origin ?? (await cursor()),
    result = "";
  const move = (p) =>
    driver.move(mac || driver.hypr ? p : screen.dipToScreenPoint(p));
  const inspect = actionGuard({
    mode,
    motion,
    clicks,
    point: cursor,
    move,
    alignPhysical: windows
      ? (target, settled) =>
          alignWindowsPointer(target, screen, driver, mode, settled)
      : undefined,
    checkContext() {
      if (token !== epoch) throw Error("Cancelled");
      if (scoped()) scope.check();
      if (revision !== undefined && revision !== displayRevision)
        throw new Reobserve();
    },
    taken: takeover,
  });
  const check = async (reviewed = false, align = false) => {
    if (reviewed) {
      clicks?.acknowledge();
      last = await cursor();
    }
    const current = await inspect(last, { align, postedFrom });
    postedFrom = undefined;
    return current;
  };
  const wait = async (ms) => {
    if (!usesSmartMovement(mode) || driver.hypr) return delay(ms);
    const end = performance.now() + ms;
    do {
      await delay(Math.min(24, end - performance.now()));
      await check();
    } while (performance.now() < end);
  };
  for (const [index, step] of steps.entries()) {
    progress.completed = index;
    progress.partial = 0;
    let s = step;
    const a = s.action;
    if (token !== epoch) throw Error("Cancelled");
    if (revision !== undefined && revision !== displayRevision)
      throw new Reobserve();
    const pointerInput = a.includes("click") || a === "scroll";
    if (!["label", "line", "box", "open", "create_text", "record"].includes(a))
      await check();
    status(tr(a.replaceAll("_", " ") + "…"));
    if (windows) ui("action", a);
    if (!localOnly && a === "click" && s.x == null && s.text) {
      s = await guard.namedClick(s.text);
      await check();
    }
    if (!localOnly && a.includes("click") && s.x == null) {
      const x = ((last.x - bounds.x) * 1000) / bounds.width,
        y = ((last.y - bounds.y) * 1000) / bounds.height;
      if (!(x >= 0 && y >= 0 && x < 1000 && y < 1000))
        throw Error("Pointer outside the primary display.");
      s = { ...s, x, y };
    }
    if (
      visualInput() &&
      (s.deletion || (a === "press" && destructive(s.text)))
    ) {
      if (!(await approveDeletion(s.deletion || s.text, clicks?.acknowledge)))
        throw Error("Deletion cancelled");
      last = await cursor();
      await check();
    }
    const before = localOnly ? {} : await guard.before(s, check);
    if (token !== epoch) throw Error("Cancelled");
    const verify = async () => {
      if (localOnly) return;
      if (token !== epoch) throw Error("Cancelled");
      const feedback = await guard.after(s, index < steps.length - 1);
      if (feedback) result = [result, feedback].filter(Boolean).join(" ");
    };
    if (before.pressed) {
      await delay(55);
      await verify();
      if (guard.unverified) break;
      continue;
    }
    if (["label", "box", "line"].includes(a)) {
      mark(s);
      continue;
    }
    if (a === "copy_region") {
      const data = await media("crop", s);
      await check();
      const prefix = "data:image/png;base64,";
      if (!data.startsWith(prefix)) throw Error("Expected a PNG screenshot");
      const image = new Blob(
        [Buffer.from(data.slice(prefix.length), "base64")],
        {
          type: "image/png",
        },
      );
      await clipboard.write([new ClipboardItem({ "image/png": image })]);
      result = localOnly ? tr("Screenshot copied") : "Screenshot copied";
      continue;
    }
    if (a === "record") {
      const data = await media("record", s.seconds);
      if (token !== epoch) return;
      const file = path.join(
        app.getPath("videos"),
        "AnyDive-" + Date.now() + ".webm",
      );
      await fs.promises.writeFile(file, Buffer.from(data));
      result = localOnly
        ? tr("Saved {file}", { file })
        : "Saved " + path.basename(file);
      continue;
    }
    if (a === "create_text") {
      document = await createText(app.getPath("userData"), s.text);
      result = [
        result,
        tr("Saved {file}", {
          file: metrics ? document : path.basename(document),
        }),
      ]
        .filter(Boolean)
        .join("\n");
      continue;
    }
    if (a === "open") {
      await openProgram(s.text, s.document ? document : undefined);
      if (token !== epoch) throw Error("Cancelled");
      if (
        !localOnly &&
        (guard.observation ||
          (index + 1 < steps.length && steps[index + 1].action !== "open"))
      )
        await delay(220);
      result = [result, tr("Requested open") + " · " + s.text]
        .filter(Boolean)
        .join("\n");
      await verify();
      if (guard.unverified) break;
      continue;
    }
    if (a === "wait") {
      await wait(400);
      continue;
    }
    if (mac && !systemPreferences.isTrustedAccessibilityClient(false))
      throw Error("Allow Accessibility in Settings to control apps.");
    if (s.x != null && (a === "move" || pointerInput)) {
      const p = {
        x:
          bounds.x +
          Math.min(bounds.width - 1, Math.round((s.x * bounds.width) / 1000)),
        y:
          bounds.y +
          Math.min(bounds.height - 1, Math.round((s.y * bounds.height) / 1000)),
      };
      const start = last;
      const frames = config.slow
        ? 16
        : windows
          ? Math.min(
              14,
              Math.ceil(Math.hypot(p.x - start.x, p.y - start.y) / 60),
            ) || 1
          : 1;
      for (let i = 1; i <= frames; i++) {
        const previous = await check();
        last = {
          x: Math.round(start.x + ((p.x - start.x) * i) / frames),
          y: Math.round(start.y + ((p.y - start.y) * i) / frames),
        };
        await move(last);
        if (mac) postedFrom = previous;
        if (windows) tracePointer(last, "move");
        if (frames > 1) await delay(12);
      }
      if (a.includes("click")) await delay(15);
      if (
        a.includes("click") ||
        (a === "scroll" && process.platform === "win32")
      )
        await check();
    }
    if (pointerInput && visibility.park(last)) {
      await delay(35);
      await check();
    }
    if (a.includes("click")) {
      if (!localOnly) await guard.recheck(before, s);
      await check(false, true);
      if (scoped()) scope.check(last);
      await driver.click(
        last,
        a === "right_click" ? "right" : "left",
        a === "double_click" ? 2 : 1,
      );
    }
    if (windows && a.includes("click")) tracePointer(last, "click");
    if (a === "scroll") {
      await check(false, true);
      if (scoped()) scope.check(last);
      await driver.scroll(s.dy);
      if (windows) tracePointer(last, "scroll", s.dy);
    }
    if (a === "press") {
      await check();
      const suspendEscape =
        !mac &&
        s.text.trim().toLowerCase() === "escape" &&
        globalShortcut.isRegistered("Escape");
      if (suspendEscape) globalShortcut.unregister("Escape");
      try {
        await driver.press(s.text);
      } finally {
        if (suspendEscape && token === epoch && (busy || voice)) watchEscape();
      }
    }
    if (a === "type") {
      for (const chunk of linux ? [s.text] : s.text.match(/.{1,60}/gsu)) {
        await check();
        await driver.type(chunk);
        progress.partial += Array.from(chunk).length;
        // Keep our own Quartz key event outside the typing detector's 32 ms window.
        await delay(mac && usesSmartMovement(mode) ? 36 : 12);
      }
    }
    // The input is already dispatched. A display change during the monitored
    // pause must not tell the next visual plan to repeat it.
    progress.completed = index + 1;
    progress.partial = 0;
    if (!localOnly) {
      const pause = config.slow ? 250 : 55;
      if (a === "press" && mac && usesSmartMovement(mode)) {
        await delay(36);
        await wait(pause - 36);
      } else await wait(pause);
    }
    await verify();
    if (guard.unverified) break;
  }
  return result;
}
async function approveDeletion(detail, acknowledge) {
  const token = epoch;
  if (!windows) {
    const { response } = await dialog.showMessageBox({
      type: "warning",
      message: tr("Confirm deletion?"),
      detail: String(detail).slice(0, 500),
      buttons: [tr("Cancel"), tr("Delete")],
      defaultId: 0,
      cancelId: 0,
    });
    if (response !== 1 || token !== epoch) return false;
  }
  acknowledge?.();
  await release();
  await delay(100);
  return token === epoch;
}
function tracePointer(point, effect, dy) {
  const bounds = screen.getDisplayNearestPoint(point).bounds;
  mark(
    {
      action: "pointer",
      effect,
      dy,
      x: point.x - bounds.x,
      y: point.y - bounds.y,
    },
    bounds,
  );
}
function windowsPilotDriver() {
  const checkPoint = (point) => {
    if (scoped()) scope.check(point);
  };
  return {
    ...driver,
    move(point, dragging) {
      if (dragging) checkPoint(point);
      driver.move(screen.dipToScreenPoint(point));
      tracePointer(point, "move");
    },
    alignPhysical(point, settled) {
      checkPoint(point);
      alignWindowsPointer(
        point,
        screen,
        driver,
        pointerMode(config.pointerMode),
        settled,
      );
    },
    click(point, button, count) {
      checkPoint(point);
      driver.click(point, button, count);
      tracePointer(point, "click");
    },
    // Pilot defines positive vertical deltas as up. Local commands use down.
    mouseButton(point, down) {
      if (down) checkPoint(screen.getCursorScreenPoint());
      driver.mouseButton(point, down);
    },
    scroll(dy, dx) {
      checkPoint(screen.getCursorScreenPoint());
      driver.scroll(-dy, dx);
      tracePointer(screen.getCursorScreenPoint(), "scroll", -dy);
    },
    press: (chord) => {
      const suspend =
        chord === "escape" && globalShortcut.isRegistered("Escape");
      if (suspend) globalShortcut.unregister("Escape");
      try {
        driver.press(chord);
      } finally {
        if (suspend && (busy || voice)) watchEscape();
      }
    },
  };
}
function visualRoute() {
  const vision = pilotProfile()
    ? activeVision()
    : { base: config.customBaseUrl, model: modelSettings(config)[provider()] };
  return require("node:crypto")
    .createHash("sha256")
    .update(
      JSON.stringify([provider(), vision.host, vision.base, vision.model]),
    )
    .digest("hex");
}
function pilotEnvironment(prepare) {
  return {
    options: config.pilot,
    sample,
    ...(mac && {
      ...require("./pilot/capture").pilotSampler(nativeImage),
      visualSession: true,
      voiceActive: () => voice,
      transcribing: () => !!dictation?.group,
      localModel: pilotProfile() && activeVision().host === "ollama",
      clearCheckpoint: () => journal?.forget(),
    }),
    displayRevision: () => displayRevision,
    capture: scoped()
      ? new WindowCapture(scope)
      : new Capture({ screen, capturer: desktopCapturer }),
    preview: previewing,
    disarm,
    async prepare() {
      if (mac && permissionState().screen !== "ready")
        throw Error("Allow screen recording for AnyDive in System Settings.");
      await prepare();
    },
    controls(display) {
      if (mac && !systemPreferences.isTrustedAccessibilityClient(false))
        throw Error("Allow Accessibility in Settings to control apps.");
      return {
        driver: windows ? windowsPilotDriver() : driver,
        postedMoves: mac,
        ...(mac && { progress: () => taskStatus?.update("Executing") }),
        ...(windows && {
          smoothClicks: true,
          validate: scoped() ? validateScope : undefined,
          checkTarget: scoped() ? () => scope.check() : undefined,
          progress: (step) => {
            taskStatus?.update("Executing");
            ui("action", step.action);
          },
          beforePointer: (point) => visibility.park(point),
        }),
        bounds: display.bounds,
        point: () => screen.getCursorScreenPoint(),
        taken: takeover,
        mode: pointerMode(config.pointerMode),
        speed: config.slow ? "deliberate" : pilotOptions(config.pilot).speed,
        mark: (s) => mark(s, display.bounds),
        approve: approveDeletion,
      };
    },
  };
}
function configured() {
  const id = config.provider || availableKey(config);
  return Boolean(id && supported(id));
}
async function acquire(token) {
  if (live || !usingPilot() || !officialOpenAI()) return connect();
  const key = await keys.read(config);
  if (token !== epoch) return;
  return connect(key);
}
function checkScope() {
  if (!scoped()) return;
  if (!visionProvider())
    throw Error(tr("Choose a compatible API or DeepSeek for window mode."));
}
function connect(preparedKey) {
  checkScope();
  if (!configured())
    throw Error(
      tr(
        "Choose a connection in Settings and save before sharing your screen.",
      ),
    );
  clearTimeout(idleTimer);
  if (live) return live;
  const mode = provider();
  const key = preparedKey ?? apiKey();
  if (gatewayTask() && !key)
    throw Error(tr("Enter the OhMyGPT key in Settings."));
  if (
    pilotProfile() &&
    !key &&
    activeVision().host !== "direct" &&
    !activeVision().optional
  )
    throw Error(activeVision().name + " · API key required.");
  if (
    mode === "deepseek" &&
    !key &&
    (!supportsPilot || activeVision().host === "direct")
  )
    throw Error(tr("Enter a DeepSeek key in Settings for this session."));
  if (mode === "vercel" && !key)
    throw Error(tr("Add your Vercel AI Gateway API key in Settings."));
  if (mode === "openrouter" && !key)
    throw Error(tr("Add your OpenRouter API key in Settings."));
  if ((mode === "api" || officialOpenAI()) && !key)
    throw Error(
      tr("Add an OpenAI API key in Settings for voice and screen requests."),
    );
  const Client = {
    deepseek: visionEnabled() ? DeepSeekVision : DeepSeek,
    chatgpt: Subscription,
    api: Live,
    gemini: Gemini,
    routerlive: Gemini,
    ollama: LocalVision,
    studio: LocalVision,
    minicpm: MiniCPM,
    openrouter: OpenRouter,
    vercel: windows ? WindowsVercel : Vercel,
    custom: officialOpenAI()
      ? windows
        ? WindowsResponses
        : OpenAIResponses
      : windows
        ? WindowsGateway
        : CustomGateway,
  }[mode];
  let settled, frameRevision, capturedRevision;
  function prepare() {
    if (!windows && visibility.park()) {
      tray.setToolTip(
        voice
          ? listeningTip()
          : Client.visualDesktop
            ? tr("{provider} · Sharing screen", { provider: visionProvider() })
            : tr("AnyDive · Working"),
      );
      settled = delay(55);
    }
  }
  const client = new Client(key, {
    visualOnly: windows,
    ...(usingPilot()
      ? {
          askUser,
          ...(mac && {
            macShortcuts: require("./mac-shortcuts").macShortcuts(shortcut),
          }),
          pilotEnv: {
            ...(mac && { dialogue: conversationFor(key) }),
            audit(text) {
              // Local Whisper submits directly through the Pilot client.
              const row =
                journal?.current ??
                (mac && voice && !dictation && client === live
                  ? journal?.start(text, client.model, "voice", key, "Whisper")
                  : undefined);
              if (!row) return;
              const audit = (entry) => journal.event(row, entry, key);
              const route = visualRoute();
              if (mac)
                audit.memory = (kind, stats) =>
                  journal?.memory(row, kind, stats);
              audit.checkpoint = (state) =>
                journal.remember(row, state, route, key);
              return audit;
            },
            ...((mac || windows) && { correctionLimit: 3 }),
            ...(windows && {
              // Activate only after Pilot has retained the goal. A rejected
              // foreground request must leave the first turn resumable.
              activateTarget: () =>
                scoped() ? activateScope(epoch) : release(),
              holdingForCommand,
              recover(message) {
                if (client !== live) return;
                const detail = tr(redact(message, key));
                finish(
                  detail + " · " + tr("Paused · Resume or add instructions"),
                );
              },
              foreground: () => scope.api.active(),
              windowState: (handle) =>
                JSON.stringify([
                  scope.api.pid(handle),
                  scope.api.bounds(handle),
                ]),
              analyzeView: require("./windows/visual-centers").analyzeView,
              clickLoop: () =>
                require("./windows/click-loop").clickLoop(sample),
              trace(row) {
                if (live !== client) return;
                const entry = require("./windows/trace").traceEntry(row, key);
                ui("trace", entry);
              },
            }),
            ...(mode === "deepseek" && {
              wire: new DeepSeekTransport(
                key,
                fetch,
                gatewayTask(),
                selectedGatewayModel(),
                activeVision(),
              ),
            }),
            ...(windowsGateway() && {
              wire: new (require("./windows/chat").ChatTransport)(
                config.customBaseUrl,
                key,
              ),
            }),
            ...pilotEnvironment(async () => {
              prepare();
              await settled;
            }),
          },
        }
      : {}),
    translate: tr,
    autonomous,
    changeGate: () => new ChangeGate(sample),
    prepare,
    provider: mode,
    visionEnabled: visionEnabled(),
    gatewayTask: gatewayTask(),
    pilotRoute: pilotProfile() ? activeVision() : undefined,
    model: pilotProfile() ? activeVision().model : modelSettings(config)[mode],
    ...(mode === "custom" ? { baseUrl: config.customBaseUrl } : {}),
    speed: config.speed,
    selected: (model) => ui("model", model),
    audioEnabled: !!config.routerAudio,
    localVoice: mode === "chatgpt" && !!config.localVoice,
    language: languageCode(config.language),
    preferences: [
      languageInstructions(config.language),
      config.preferences,
      scoped()
        ? "Only the selected window is visible. Stay inside it. Do not launch, switch, close or resize windows. Use coordinates relative to the supplied image."
        : "",
    ]
      .filter(Boolean)
      .join("\n"),
    cancel,
    shortcuts,
    observe: (frame, share = true) => {
      // A continuous video provider can capture between tool calls. Bind its
      // plan to the observed frame, not the next background capture.
      frameRevision = capturedRevision;
      return windows || Client.visualDesktop
        ? guard.observePixels(frame, visualInput() && !previewing())
        : guard.observe(frame, share && config.shareControls === true);
    },
    point: (text) => !windows && guard.point(text, config.language),
    act: (steps, localOnly, metrics) => {
      if (live !== client) throw Error("Cancelled");
      return act(
        steps,
        !!localOnly && !steps.some((s) => needsReview(s)),
        Client !== DeepSeek,
        Client === DeepSeek ? metrics : undefined,
        frameRevision,
      );
    },
    done(message) {
      if (client !== live) return;
      finish(message, true);
      if (supportsPilot) readReply(message);
      else if (
        voice &&
        dictation &&
        config.speakReplies &&
        !dictation.active &&
        !dictation.committed
      )
        void narrator.say(message)?.catch(() => {});
    },
    preview: () => visibility?.restore(),
    error: (message) => {
      stop(tr(redact(message, key)));
      if (
        mode === "chatgpt" &&
        /Sign in with ChatGPT|available ChatGPT vision model|Codex CLI/.test(
          message,
        )
      )
        ui("reconnect");
    },
    status: (text, phase) => {
      if (!busy) taskStatus?.start();
      taskStatus?.update(phase);
      busy = true;
      ui("busy", true);
      watchEscape();
      status(tr(text));
    },
    frame: async (background = false) => {
      const token = epoch;
      if (background !== true) prepare();
      await settled;
      if (token !== epoch || reviewing()) return "";
      const count = reviewCount();
      while (token === epoch && count === reviewCount() && !reviewing()) {
        const revision = displayRevision;
        let frame;
        try {
          frame =
            (!windows &&
              !Client.visualDesktop &&
              background !== true &&
              guard.takeFrame()) ||
            (await media("frame"));
        } catch (error) {
          if (revision !== displayRevision) continue;
          throw error;
        }
        if (revision !== displayRevision) continue;
        if (token !== epoch || count !== reviewCount() || reviewing())
          return "";
        capturedRevision = revision;
        if (background !== true) frameRevision = revision;
        return frame;
      }
      return "";
    },
    arm,
  });
  if (suspended && client.pilot) client.pilot.restoreTask(suspended);
  suspended = null;
  live = client;
  return client;
}
ipcMain.handle("settings", () => {
  const current = settings();
  startupAccess = false;
  return current;
});
if (mac) {
  ipcMain.handle("forgetAllKeys", (event) => {
    checkBar(event);
    const next = accounts.withoutKeys(config);
    accounts.write(configPath, next);
    config = next;
    sessionKey =
      otherVisionKey =
      customVoiceKey =
      deepSeekSpeechKey =
      gatewaySpeechKey =
        "";
    stop();
    clearConversation();
    journal?.forget();
    return settings();
  });
  ipcMain.handle("forgetPilotKey", (event, scope) => {
    checkBar(event);
    const next = { ...config };
    accounts.forget(next, scope);
    const visual = accounts.id(accounts.vision(activeVision())) === scope;
    const speech = accounts.id(accounts.currentVoice(config)) === scope;
    if (visual && pilotProfile()) next.autoVisionProvider = null;
    accounts.write(configPath, next);
    config = next;
    if (visual) otherVisionKey = sessionKey = "";
    if (speech) customVoiceKey = deepSeekSpeechKey = gatewaySpeechKey = "";
    if (visual || speech) stop();
    if (visual) {
      clearConversation();
      journal?.forget();
    }
    return settings();
  });
}
if (supportsPilot) {
  ipcMain.handle("pilotCatalog", async (event, details) => {
    checkBar(event);
    if (windows && details.host === "ollama") throw Error("Unavailable");
    const r = routes.resolveVision(details, true);
    const key = visionKey(r, details.key?.trim());
    if (!key && !r.optional) throw Error(r.name + " · API key required.");
    try {
      return await routes.catalog(r, key);
    } catch (e) {
      if (e.cause?.code)
        throw Error(new URL(r.base).host + " · " + e.cause.code);
      if (e instanceof SyntaxError)
        throw Error("Invalid model catalog. Check the base URL.");
      throw e;
    }
  });
  ipcMain.handle("checkPilotVoice", async (event, d) => {
    checkBar(event);
    if (d.host === "apple") {
      if (!mac) throw Error("Unavailable");
      if (!["auto", "zh-CN", "zh-TW", "zh-HK", "en-US"].includes(d.model))
        throw Error("Unsupported language");
      const info = require("./mac-speech").macSpeechInfo(d.model);
      if (!info.onDeviceSupported || !info.available)
        throw Error(tr("On-device speech unavailable."));
      return info.locale;
    }
    const custom =
      d.host === "compatible" ? customVoiceRoute(d.base, d.model) : null;
    const gw = d.host === "gateway";
    if (gw) routes.gatewayLine(d.line);
    if (
      !custom &&
      (gw ? !gatewayVoices.includes(d.model) : speechModel(d.model) !== d.model)
    )
      throw Error("Choose a supported voice model.");
    const entered = d.key?.trim();
    const key = custom
      ? customCredential(custom, entered)
      : gw
        ? voiceCredential(
            accounts.voice("gateway", d.line, null, d.model),
            entered,
          )
        : officialVoiceKey(entered);
    if (!key && !custom) throw Error("Voice API key required.");
    const { Dictation } = require("./dictation");
    return new Promise((resolve, reject) => {
      const probe = new Dictation(
        key,
        { close() {} },
        {
          model: d.model,
          line: d.line,
          customVoice: custom,
          translate: tr,
          error: (m) => reject(Error(m)),
          probe: () => {
            const host = probe.host;
            probe.close();
            resolve(host);
          },
        },
      );
    });
  });
}
if (!windows) {
  ipcMain.handle("localModels", (_, id) => discover(id));
  ipcMain.handle("localSetup", () => localSetup());
  ipcMain.handle("localGuide", () => openGuide("local.md"));
}
ipcMain.handle("getKey", (_, id) => {
  if (id === "deepseek")
    return shell.openExternal("https://platform.deepseek.com/api_keys");
  if (id === "vercel")
    return shell.openExternal(
      "https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai-gateway%2Fapi-keys&title=AI+Gateway+API+Keys",
    );
  if (id === "gemini")
    return shell.openExternal("https://aistudio.google.com/apikey");
  if (id === "routerlive" || id === "openrouter")
    return shell.openExternal("https://openrouter.ai/settings/keys");
  if (id === "api")
    return shell.openExternal("https://platform.openai.com/api-keys");
});
ipcMain.handle("save", (event, prefs) => {
  if (mac) checkBarSender(event);
  const previousRoute = mac && usingPilot() ? visualRoute() : null;
  if (
    !supported(prefs.provider) ||
    (windows && prefs.pilotVision?.host === "ollama")
  )
    throw Error("Unavailable");
  // On Mac the account store owns the Pilot key, including session-only mode.
  // Avoid a second encrypted copy in the legacy single-endpoint slot.
  const macPilot = mac && prefs.provider === "deepseek";
  const next = saveConfig(
    config,
    macPilot ? { ...prefs, key: "", requireKey: false } : prefs,
    safeStorage,
  );
  if (windows) {
    delete next.dryRun;
    next.shareControls = false;
    next.earlyVoice = false;
  }
  if (mac) next.earlyVoice = prefs.earlyVoice ?? config.earlyVoice !== false;
  const previousVoice = configuredSpeech(config);
  next.speakReplies =
    typeof prefs.speakReplies === "boolean"
      ? prefs.speakReplies
      : config.speakReplies === true;
  delete next.qwen;
  next.appleSpeech = !!(
    mac &&
    next.provider === "deepseek" &&
    prefs.appleSpeech &&
    prefs.realtimeSpeech &&
    !prefs.remove
  );
  if (supportsPilot) {
    next.appleLocale = ["zh-CN", "zh-TW", "zh-HK", "en-US", "auto"].includes(
      prefs.appleLocale,
    )
      ? prefs.appleLocale
      : config.appleLocale || "auto";
    next.speechRate = require("./mac-narration").speechRate(
      prefs.speechRate ?? config.speechRate ?? 1,
    );
  }
  const useDeepSeekVoice =
    !next.appleSpeech &&
    supportsPilot &&
    next.provider === "deepseek" &&
    prefs.realtimeSpeech &&
    !prefs.remove;
  const profile = supportsPilot && next.provider === "deepseek";
  const newRoute = profile
    ? routes.resolveVision({
        ...prefs.pilotVision,
        line: prefs.gatewayLine,
        ...(prefs.baseUrl &&
          prefs.pilotVision.host === "direct" && {
            base: prefs.baseUrl,
          }),
      })
    : null;
  if (
    macPilot &&
    newRoute.host === "direct" &&
    newRoute.base !== next.deepseekBaseUrl
  )
    throw Error("DeepSeek endpoint mismatch.");
  const custom =
    useDeepSeekVoice && prefs.customPilotVoice
      ? customVoiceRoute(
          prefs.customPilotVoice.base,
          prefs.customPilotVoice.model,
        )
      : null;
  const useGateway =
    useDeepSeekVoice && !custom && gatewayVoices.includes(prefs.speechModel);
  next.deepseekGateway = newRoute?.host === "gateway";
  const nextCustomKey = custom
    ? customCredential(custom, prefs.customPilotKey?.trim())
    : "";
  const nextVisionKey =
    profile &&
    (mac || newRoute.host !== "gateway") &&
    !["direct", "ollama"].includes(newRoute.host)
      ? visionKey(newRoute, prefs.pilotKey?.trim())
      : "";
  if (profile) {
    routes.gatewayLine(prefs.gatewayLine);
    next.gatewayLine = prefs.gatewayLine;
    next.pilotVision = {
      host: newRoute.host,
      model: newRoute.model,
      effort: newRoute.effort,
      ...(["compatible", "direct"].includes(newRoute.host) && {
        base: newRoute.base,
      }),
    };
    if (next.deepseekGateway) next.deepseekGatewayModel = newRoute.model;
    next.customPilotVoice = custom || undefined;
    if (
      !newRoute.optional &&
      !["direct", "gateway"].includes(newRoute.host) &&
      !nextVisionKey
    )
      throw Error(newRoute.name + " · API key required.");
  }
  const nextGatewayKey =
    useGateway || (!mac && next.deepseekGateway)
      ? voiceCredential(
          accounts.voice("gateway", prefs.gatewayLine, null, prefs.speechModel),
          prefs.gatewaySpeechKey?.trim(),
        )
      : "";
  const nextSpeechKey =
    useDeepSeekVoice && !useGateway && !custom
      ? voiceCredential(
          accounts.voice("official"),
          prefs.deepseekSpeechKey?.trim(),
        )
      : "";
  if (supportsPilot && next.provider === "deepseek") {
    next.deepseekRealtime = !!prefs.realtimeSpeech && !prefs.remove;
    next.deepseekSpeechModel = deepSeekSpeechModel(
      custom ? undefined : (prefs.speechModel ?? previousVoice.speechModel),
    );
    next.autoListen = false;
    if (
      (useGateway && !nextGatewayKey) ||
      (next.deepseekGateway && !(mac ? nextVisionKey : nextGatewayKey))
    )
      throw Error("Enter the OhMyGPT API key.");
    if (
      nextGatewayKey &&
      [
        process.env.DEEPSEEK_API_KEY,
        prefs.key,
        sessionKey,
        deepSeekSpeechKey,
        nextSpeechKey,
        nextCustomKey,
        ...(!next.deepseekGateway ? [nextVisionKey] : []),
        process.env.OPENAI_API_KEY,
      ].includes(nextGatewayKey)
    )
      throw Error("Use a separate OhMyGPT API key.");
    if (
      nextSpeechKey &&
      nextSpeechKey ===
        (process.env.DEEPSEEK_API_KEY || prefs.key || sessionKey)
    )
      throw Error("Use a separate OpenAI key for Realtime.");
  } else if (speechSource(next)) {
    next.realtimeSpeech = prefs.realtimeSpeech ?? previousVoice.realtimeSpeech;
    if (next.realtimeSpeech) next.autoListen = false;
    next.speechModel = speechModel(
      prefs.speechModel ?? previousVoice.speechModel,
    );
  } else {
    if (!windows) delete next.realtimeSpeech;
    if (config.qwen) next.speechModel = previousVoice.speechModel;
  }
  next.pilot = pilotOptions(prefs.pilot ?? config.pilot);
  const nextKey =
    prefs.provider === "deepseek" && (!profile || newRoute.host === "direct")
      ? mac && profile
        ? prefs.remove
          ? ""
          : visionKey(newRoute, prefs.key?.trim())
        : safeReadKey("deepseek", next, safeStorage) ||
          (prefs.remove ||
          (newRoute && !routes.sameEndpoint(newRoute, activeVision()))
            ? ""
            : sessionKey)
      : "";
  if (
    prefs.provider === "deepseek" &&
    (!profile || newRoute.host === "direct") &&
    !nextKey &&
    !prefs.remove
  )
    throw Error(tr("Enter your DeepSeek API key in Settings."));
  if (prefs.provider === "openrouter") {
    const entry = routerList?.find((m) => m.id === prefs.model);
    next.routerAudio = entry?.audio ?? prefs.model === defaults.openrouter;
    if (!next.routerAudio) next.autoListen = false;
  }
  const sameConnection =
    windows &&
    !!(suspended || live?.pilot?.pending || questions.pending) &&
    next.provider === provider() &&
    !prefs.remove &&
    !prefs.key &&
    !prefs.pilotKey &&
    (!profile || newRoute.host !== "direct" || nextKey === sessionKey) &&
    nextVisionKey === otherVisionKey &&
    nextGatewayKey === gatewaySpeechKey &&
    (profile
      ? routes.sameEndpoint(newRoute, activeVision()) &&
        newRoute.model === activeVision().model
      : next.customBaseUrl === config.customBaseUrl &&
        next.customSecret === config.customSecret &&
        next.models.custom === config.models?.custom);
  if (windows) delete next.autoVisionProvider;
  else if (
    next.provider !== provider() ||
    nextKey !== sessionKey ||
    nextVisionKey !== otherVisionKey ||
    (profile &&
      routes.recipient(newRoute) !== routes.recipient(activeVision())) ||
    next.deepseekGateway !== gatewayTask() ||
    (next.deepseekGateway &&
      ((!mac && nextGatewayKey !== gatewaySpeechKey) ||
        next.deepseekGatewayModel !== selectedGatewayModel())) ||
    next.customBaseUrl !== config.customBaseUrl ||
    next.customSecret !== config.customSecret ||
    (next.provider === "custom" &&
      (prefs.remove || next.models.custom !== config.models?.custom))
  ) {
    next.autoVisionProvider = null;
  }
  if (macPilot) {
    if (newRoute.host === "direct" && !directEnvironment(newRoute))
      delete next.deepseekSecret;
    if (!directEnvironment(newRoute))
      accounts.put(
        next,
        accounts.vision(newRoute),
        newRoute.host === "direct" ? nextKey : nextVisionKey,
        prefs.rememberVision,
        safeStorage,
      );
    accounts.put(
      next,
      accounts.currentVoice(next),
      nextCustomKey || nextGatewayKey || nextSpeechKey,
      prefs.rememberVoice,
      safeStorage,
    );
    accounts.write(configPath, next);
  } else fs.writeFileSync(configPath, JSON.stringify(next), { mode: 0o600 });
  config = next;
  if (locale !== language(config.interfaceLanguage)) {
    locale = language(config.interfaceLanguage);
    updateTrayMenu();
  }
  otherVisionKey = nextVisionKey;
  customVoiceKey = nextCustomKey;
  sessionKey = nextKey;
  deepSeekSpeechKey = nextSpeechKey;
  gatewaySpeechKey = nextGatewayKey;
  stop("", sameConnection);
  if (
    mac &&
    (prefs.remove ||
      (previousRoute && (!usingPilot() || previousRoute !== visualRoute())))
  ) {
    clearConversation();
    journal?.forget();
  }
  preloadKey();
  return settings();
});
// A non-activating macOS panel can leave the previous app owning keyboard
// input even after Chromium selected the next text field.
if (mac)
  ipcMain.on("settings-edit-focus", (event) => {
    if (
      !showingSettings ||
      !bar ||
      bar.isDestroyed() ||
      !bar.isVisible() ||
      event.sender !== bar.webContents ||
      event.senderFrame !== bar.webContents.mainFrame
    )
      return;
    if (!bar.isFocused()) bar.focus();
    if (!bar.webContents.isFocused()) bar.webContents.focus();
  });
ipcMain.on("resize", (event, height, settings, mode) => {
  if (
    !bar ||
    bar.isDestroyed() ||
    event.sender !== bar.webContents ||
    !Number.isFinite(height) ||
    typeof settings !== "boolean"
  )
    return;
  showingSettings = settings;
  barMode = windows
    ? mode
    : mac
      ? replyControl()
        ? "replies"
        : "mac"
      : undefined;
  const bounds = bar.getBounds();
  const area = screen.getDisplayMatching(bounds).workArea;
  const next = layout.place(area, bounds, height, settings, barMode);
  if (Object.keys(next).some((key) => next[key] !== bounds[key]))
    bar.setBounds(next);
});
ipcMain.on("stop", (_, reason) => stop("", reason === "settings"));
ipcMain.on("hide", hideBar);
ipcMain.on("audio", (_, bytes) => {
  if (voice && !reviewing())
    (dictation || live)?.audio(
      playback.blocksMicrophone && dictation ? Buffer.alloc(960) : bytes,
    );
});
ipcMain.handle("voice", async (_, automatic = false) => {
  const requested = epoch;
  const speech = configuredSpeech(config);
  const source = speechSource(config);
  const cloud = source && speech.realtimeSpeech;
  const apple =
    mac && cloud && source === "deepseekVoice" && config.appleSpeech === true;
  if (
    (provider() === "deepseek" ||
      (windows && ["custom", "vercel"].includes(provider()))) &&
    !cloud
  )
    throw Error(tr("Text only"));
  // An explicit voice start is a barge-in request. Allow it while the model
  // is thinking so the first spoken turn can interrupt the active task.
  if (cloud && (automatic || voice)) return;
  if (
    !cloud &&
    (["studio", "ollama", "vercel", "custom"].includes(provider()) ||
      (provider() === "chatgpt" && config.localVoice)) &&
    !whisperLanguage(config.language)
  )
    throw Error(
      "Whisper cannot transcribe this language. Use text or change your connection or language.",
    );
  if (provider() === "api" && !apiKey())
    throw Error("Add an OpenAI API key in Settings first.");
  if (mac)
    await requestMicrophone(
      systemPreferences,
      automatic ? null : openMicrophone,
    );
  if (requested !== epoch) return;
  let client;
  try {
    client = await acquire(requested);
  } catch (e) {
    if (provider() === "chatgpt") ui("reconnect");
    throw e;
  }
  if (requested !== epoch || !client) return;
  if (cloud) {
    // Bind both route and credential to the exact model. Never fall back across hosts.
    const custom =
      !apple && source === "deepseekVoice" ? config.customPilotVoice : null;
    const gateway =
      !apple &&
      !custom &&
      source === "deepseekVoice" &&
      gatewayVoices.includes(speech.speechModel);
    if (gateway && !gatewaySpeechKey)
      throw Error(tr("Enter the OhMyGPT key in Settings."));
    let speechKey;
    try {
      speechKey = apple
        ? ""
        : custom
          ? customVoiceKey
          : gateway
            ? gatewaySpeechKey
            : source === "deepseekVoice"
              ? require("./providers").deepSeekVoiceKey(
                  config,
                  safeStorage,
                  deepSeekSpeechKey,
                )
              : source === "api"
                ? readKey("api", config, safeStorage)
                : client.key;
    } catch {
      throw Error(
        tr("Could not read the OpenAI Realtime key. Check Settings."),
      );
    }
    if (!apple && !speechKey && !custom)
      throw Error(tr("Add an OpenAI API key in Settings first."));
    if (
      source === "deepseekVoice" &&
      speechKey &&
      !(gateway && gatewayTask()) &&
      !(
        pilotProfile() &&
        activeVision().host === "openai" &&
        !gateway &&
        !custom
      ) &&
      !(custom && activeVision().base === custom.base) &&
      speechKey === apiKey()
    )
      throw Error("Use a separate OpenAI key for Realtime.");
    const { Silero } = require("./silero");
    const { Dictation } = require("./dictation");
    status(tr(apple ? "Preparing Apple Speech…" : "Preparing realtime voice…"));
    const vad = await Silero.create();
    if (requested !== epoch || client !== live || voice) {
      await vad.close();
      return;
    }
    if (!scoped()) await release();
    if (requested !== epoch || client !== live || voice) {
      await vad.close();
      return;
    }
    const model = custom?.model || speech.speechModel;
    const newVoiceRow = (text) =>
      pilotProfile()
        ? journal?.start(text, activeVision().model, "voice", speechKey, model)
        : undefined;
    // Pilot only prepares the screen and connection at voice onset. All
    // launches go through the same screenshot-driven task as typed commands.
    const callbacks = {
      onsetFrames: () => (speechTurn.protected ? 4 : 2),
      settleMs: () => (questions.pending ? 1000 : 700),
      model: speech.speechModel,
      longSpeech: pilotProfile(),
      mergeMs: pilotProfile() ? 350 : undefined,
      line: config.gatewayLine,
      customVoice: custom,
      translate: tr,
      begin({ first }) {
        if (first) {
          speechTurn.begin();
        }
        if (speechTurn.candidate || questions.pending) return;
        speechTurn.stop();
        if (busy || client.pilot?.run) client.interrupt();
        if (first) {
          journal?.finish("interrupted");
          client.pilot?.speaking();
          finish(tr("Listening to you…"));
        } else status(tr("Listening to you…"));
      },
      clear() {
        speechTurn.stop();
        speechTurn.candidate = null;
        client.pilot?.clearSpeechFrame();
        ui("caption", null);
      },
      status(message) {
        if (client === live && speechTurn.candidate && !dictation?.group) {
          speechTurn.candidate = null;
          ui("caption", { text: "", final: false });
          return;
        }
        if (client === live && !busy && !speechTurn.candidate) {
          if (!dictation?.group) {
            client.pilot?.clearSpeechFrame();
            ui("caption", { text: "", final: false });
          }
          status(message);
        }
      },
      level(p) {
        if (client === live && (busy || (mac && p >= 0.6)))
          client.pilot?.candidate(p, busy);
        ui("level", p);
      },
      caption(text) {
        if (client === live && speechTurn.caption(text))
          ui("caption", { text, final: false });
      },
      async final(text, metrics) {
        if (client !== live || !voice) return;
        if (!speechTurn.final(text))
          return ui("caption", { text: "", final: false });
        ui("caption", { text, final: true });
        if (questions.pending) return answerQuestion(text);
        void submit(text, metrics);
      },
      async issue(text, metrics, problem) {
        if (client !== live || !voice) return;
        if (speechTurn.candidate || questions.pending) {
          speechTurn.candidate = null;
          ui("caption", { text: "", final: false });
          return;
        }
        const row = newVoiceRow(text);
        const message = [
          problem?.part ? "#" + problem.part : "",
          tr(problem?.reason || "Empty or invalid transcript."),
          tr("Please repeat the full instruction."),
        ]
          .filter(Boolean)
          .join(" ");
        journal?.voice(row, text, metrics, speechKey);
        journal?.finish("failed", message, row);
        client.pilot?.clearSpeechFrame();
        ui("caption", { text: text.slice(-1200), final: true });
        status(message);
      },
      error(message) {
        if (client === live) {
          if (!journal?.current) newVoiceRow("");
          stop(message);
        }
      },
    };
    if (apple) {
      let recognizer;
      try {
        recognizer = new (require("./mac-speech").MacSpeech)(
          config.appleLocale || "auto",
          false,
          tr,
        );
        const ready = await recognizer.ready;
        if (requested !== epoch || client !== live || voice) {
          recognizer.close();
          await vad.close();
          return;
        }
        if (!ready.onDevice) throw Error(tr("On-device speech unavailable."));
        dictation = new (require("./native-dictation").NativeDictation)(
          recognizer,
          vad,
          callbacks,
        );
      } catch (error) {
        recognizer?.close();
        await vad.close();
        if (requested === epoch) throw error;
        return;
      }
    } else dictation = new Dictation(speechKey, vad, callbacks);
  } else if (client.voiceReady) {
    watchEscape();
    ui("busy", true);
    status(
      provider() === "chatgpt" && !config.localVoice
        ? tr("Connecting to ChatGPT…")
        : liveModels[provider()]
          ? tr("Connecting to Gemini Live…")
          : provider() === "openrouter"
            ? tr("Preparing OpenRouter…")
            : provider() === "minicpm"
              ? tr("Loading MiniCPM Live…")
              : tr("Checking local Whisper…"),
    );
    await client.voiceReady();
  }
  if (requested !== epoch) return;
  if (scoped()) {
    try {
      await activateScope(requested);
    } catch (error) {
      stop();
      throw error;
    }
  } else if (!cloud) await release();
  if (requested !== epoch) return;
  if (
    cloud &&
    client.pilot &&
    (windows || permissionState().screen === "ready")
  ) {
    try {
      client.pilot.listen();
    } catch {}
  }
  voice = true;
  taskStatus?.finish(true);
  ui("busy", false);
  tray.setToolTip(listeningTip());
  watchEscape();
  status(tr("Listening…"));
  return {
    capture:
      provider() !== "deepseek" &&
      !scoped() &&
      !driver.hypr &&
      !officialOpenAI() &&
      !windowsGateway(),
    rate: cloud ? 24000 : client.rate || 24000,
  };
});
ipcMain.on("warm", async (event) => {
  if (usingPilot()) {
    if (event.sender !== bar?.webContents || busy || voice || live) return;
    const token = epoch;
    try {
      const client = await acquire(token);
      if (!client || token !== epoch || client !== live || busy || voice)
        return;
      client.pilot.wire.warm();
      clearIdleTaskTimer();
      if (mac)
        idleTimer = setTimeout(() => {
          if (live === client && !busy && !voice) {
            client.close();
            live = null;
          }
        }, idleClientMs);
    } catch {}
    return;
  }
  if (!configured() || provider() !== "chatgpt" || live || busy || voice)
    return;
  try {
    const candidate = connect();
    const report = candidate.error;
    candidate.error = (message) => {
      if (busy || voice) report(message);
      else if (live === candidate) {
        live = null;
        if (
          /Sign in with ChatGPT|available ChatGPT vision model|Codex CLI/.test(
            message,
          )
        )
          ui("reconnect");
      }
    };
    idleTimer = setTimeout(() => {
      if (live === candidate) {
        candidate.close();
        live = null;
      }
    }, idleClientMs);
  } catch (e) {
    if (/Codex CLI/.test(e.message)) ui("reconnect");
  }
});
ipcMain.on("command", (event, input, id) => {
  if (typeof input !== "string" || !input.trim()) return;
  if (
    id !== undefined &&
    (event.sender !== bar?.webContents ||
      !questions.pending ||
      questionId !== id)
  )
    return;
  dictation?.invalidate();
  if (questions.pending) return answerQuestion(input);
  return submit(input);
});
async function submit(input, voiceMetrics) {
  if (!input.trim()) return;
  if (windows && !live?.pilot?.pending && !suspended?.pending)
    ui("trace", null);
  const submitted = performance.now();
  const visual = visualInput();
  let saved;
  if (mac && /^(恢复上次任务|resume last task)[。.!！]?$/i.test(input.trim())) {
    if (busy || !usingPilot() || previewing() || !journal)
      return status(tr("No task is paused."));
    if (!live?.pilot?.pending) {
      const token = epoch;
      await journal.ready;
      if (epoch !== token || busy || !usingPilot() || previewing()) return;
      saved = journal.recovery(visualRoute());
      if (!saved) return status(tr("No task is paused."));
    }
    input = "resume";
  }
  const step = !visual && shortcuts.match(input, config.language);
  const target = !visual && !step && pointTarget(input, config.language);
  if (!step && !configured() && !target) {
    ui("setup", input);
    return;
  }
  live?.pilot?.dialogue?.cancelBackground("preempted");
  if (live?.pilot && !busy && !live.pilot.run) cancel();
  else if (live) live.interrupt();
  else cancel();
  driver.beginKeyboardWatch?.();
  watchEscape();
  clearTimeout(idleTimer);
  const token = epoch;
  busy = true;
  tellWorkbench({ type: "result", text: "" });
  taskStatus?.start(step ? "Executing" : "Working");
  ui("busy", true);
  try {
    if (journal && (pilotProfile() || usingPilot())) {
      const historyKey = apiKey() || "";
      const row = journal.start(
        saved?.updates.at(-1)?.text ?? input,
        pilotProfile()
          ? activeVision().model
          : modelSettings(config)[provider()],
        voiceMetrics ? "voice" : "text",
        historyKey,
        voiceMetrics
          ? config.customPilotVoice?.model ||
              configuredSpeech(config).speechModel
          : "",
      );
      journal.voice(row, input, voiceMetrics, historyKey);
    }
    if (scoped()) {
      checkScope();
      if (voiceMetrics) scope.check();
      else if (!usingPilot()) await activateScope(token);
    } else if (token === epoch && !(windows && usingPilot() && !voiceMetrics))
      await release();
    if (token !== epoch) return;
    if (step) {
      if (!["label", "open", "record"].includes(step.action)) await delay(35);
      if (token !== epoch) return;
      const result = await act([step], true);
      if (token === epoch) {
        if (!previewing()) shortcuts.completed(step);
        finish(result || tr("Done"), true);
      }
    } else {
      if (target) {
        arm();
        status(tr("Looking…"));
      }
      if (!visual && (await guard.point(input, config.language))) {
        if (token === epoch) finish(tr("Marked"));
        return;
      }
      if (token !== epoch) return;
      if (!configured()) {
        finish(tr("Couldn’t match a control in the active window."));
        ui("setup", input);
        return;
      }
      const loading = performance.now();
      const client = await acquire(token);
      if (!client || token !== epoch || live !== client) return;
      if (
        saved &&
        (visualRoute() !== saved.route || !client.pilot?.restore(saved))
      )
        return finish(tr("No task is paused."));
      if (client.pilot) {
        client.pilot.env.voiceMetrics = voiceMetrics;
        client.pilot.env.submitted = submitted;
        client.pilot.env.clientWait = performance.now() - loading;
      }
      const request = client.ask(input);
      const requestEpoch = epoch;
      await request.catch((e) => {
        if (requestEpoch === epoch) client.fail(e.message);
      });
    }
  } catch (e) {
    if (token === epoch) {
      const message = tr(redact(e.message));
      if (!pauseWindowsTask(message)) stop(message);
    }
  }
}
function windowFor(file, options) {
  const win = new BrowserWindow({
    frame: false,
    transparent: true,
    resizable: false,
    hasShadow: false,
    show: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      sandbox: true,
      contextIsolation: true,
      backgroundThrottling: false,
    },
    ...options,
  });
  win.setAlwaysOnTop(true, "floating");
  win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (e) => e.preventDefault());
  win.loadFile(path.join(__dirname, file + ".html"));
  return win;
}
function cleanup() {
  questions.cancel();
  speechTurn.clear();
  taskStatus?.finish();
  keys.clear();
  guard.reset();
  epoch++;
  disarm();
  stopActiveWatch?.();
  stopActiveWatch = null;
  clearTimeout(idleTimer);
  clearTimeout(escapeTimer);
  clearTimeout(clearMarks);
  dictation?.close();
  dictation = null;
  live?.close();
  live = null;
  auth?.close();
  auth = null;
}
async function checkScreenFrame() {
  const image = nativeImage.createFromDataURL(await media("frame"));
  if (image.isEmpty()) throw Error("Could not decode the screen image.");
  return image.getSize();
}
if (supportsPilot && process.argv.includes("--check-local-settings")) {
  app.whenReady().then(async () => {
    const { input, screen, mic } = permissionState();
    const result = {
      input,
      screen,
      mic,
      app: app.getName(),
      configured: false,
      credentialReady: false,
    };
    try {
      const prefs = JSON.parse(
        fs.readFileSync(
          path.join(app.getPath("userData"), "preferences.json"),
          "utf8",
        ),
      );
      result.configured = !!prefs.onboarded;
      if (mac && prefs.provider === "deepseek") {
        const target = accounts.vision(routes.currentVision(prefs));
        result.credentialReady =
          !!accounts.get(prefs, target, safeStorage) ||
          !!(
            target.host === "direct" &&
            safeReadKey("deepseek", prefs, safeStorage)
          );
        result.effort = target.effort;
      }
      if (windows && speechSource(prefs) === "api") {
        result.realtimeEnabled = configuredSpeech(prefs).realtimeSpeech;
        result.realtimeKeyReady = !!readKey("api", prefs, safeStorage);
      }
      if (prefs.provider === "custom" && prefs.customBaseUrl === openAIBase) {
        result.credentialReady = !!(await keys.read(prefs));
        keys.clear();
      } else if (windows && prefs.provider === "custom") {
        result.credentialReady = !!readKey("custom", prefs, safeStorage, {});
      }
    } catch {}
    process.stdout.write(JSON.stringify(result) + "\n", () => app.quit());
  });
} else if (mac && process.argv.includes("--test-openai-dsl")) {
  app.whenReady().then(async () => {
    let result;
    try {
      config = JSON.parse(
        fs.readFileSync(
          path.join(app.getPath("userData"), "preferences.json"),
          "utf8",
        ),
      );
      if (!officialOpenAI()) throw Error("Configuration unavailable");
      const start = performance.now();
      const key = await keys.read(config);
      if (!key) throw Error("Configuration unavailable");
      const credentialMs = Math.round(performance.now() - start);
      result = { credentialMs, ...(await require("./pilot/probe").probe(key)) };
    } catch (e) {
      result = {
        failed: true,
        code: String(e.code || "").slice(0, 60),
        param: String(e.param || "").slice(0, 60),
        reason: redact(e.message).slice(0, 120),
      };
    }
    process.stdout.write(JSON.stringify(result) + "\n", () => app.quit());
  });
} else if (mac && process.argv.includes("--desktop-access-status")) {
  app.whenReady().then(() => {
    const { input, screen } = permissionState();
    process.stdout.write(JSON.stringify({ input, screen }) + "\n", () =>
      app.quit(),
    );
  });
} else if (mac && process.argv.includes("--test-screen-frame")) {
  app.whenReady().then(async () => {
    try {
      const size = await checkScreenFrame();
      if (process.argv.includes("--test-stream")) {
        const cap = new Capture({ screen, capturer: desktopCapturer });
        try {
          cap.select();
          await delay(450);
          const { metrics } = await cap.frame(
            null,
            new AbortController().signal,
          );
          size.source = metrics.source;
          cap.fence();
          const cropped = await cap.frame(
            { x: 0, y: 0, w: 250, h: 250 },
            new AbortController().signal,
          );
          const crop = nativeImage.createFromDataURL(cropped.images[1]);
          if (crop.isEmpty()) throw Error("Invalid crop");
          size.crop = crop.getSize();
          size.captureMs = Math.round(metrics.capture);
        } finally {
          cap.stop();
        }
      }
      process.stdout.write(JSON.stringify(size) + "\n", () => app.quit());
    } catch (error) {
      process.stderr.write(error.message + "\n", () => app.exit(1));
    }
  });
} else if (!app.requestSingleInstanceLock() || process.argv.includes("--stop"))
  app.quit();
else
  app.whenReady().then(async () => {
    if (!windows)
      await refresh().catch(() =>
        console.warn("Application discovery unavailable"),
      );

    configPath = path.join(app.getPath("userData"), "preferences.json");
    if (fs.existsSync(configPath)) {
      try {
        const saved = JSON.parse(fs.readFileSync(configPath, "utf8"));
        if (saved && typeof saved === "object") config = saved;
      } catch {
        console.warn("Could not read preferences. Using defaults.");
      }
    }
    if (mac) {
      try {
        const migrated = accounts.migrate(config, safeStorage);
        if (migrated !== config) {
          accounts.write(configPath, migrated);
          config = migrated;
        }
      } catch {
        console.warn(
          "Saved credentials could not be migrated. Original settings retained.",
        );
      }
    }
    sessionKey = safeReadKey("deepseek", config, safeStorage) || "";
    if (windows) delete config.dryRun;
    // Do not auto-connect an imported local-service or Apple speech profile.
    if (
      windows &&
      (config.pilotVision?.host === "ollama" ||
        config.appleSpeech ||
        (config.provider && !supported(config.provider)))
    ) {
      config = {
        ...config,
        onboarded: false,
        autoListen: false,
        pilotVision: undefined,
        appleSpeech: false,
        deepseekRealtime: false,
      };
    }
    if (supportsPilot) {
      journal = new ControlHistory(
        path.join(path.dirname(configPath), "control-history.bin"),
        safeStorage.scoped?.("history") ?? safeStorage,
        config.recordHistory !== false,
      );
      if (safeStorage.endMigration) {
        // Resolve all legacy reads at startup, never during a desktop action.
        await journal.ready;
        try {
          if (memorySettings().restore)
            await require("./mac-vault").migrateSnapshot(
              memoryFile(),
              safeStorage.scoped("conversation"),
            );
        } catch {
          console.warn("Previous conversation retained but unavailable.");
        }
        safeStorage.endMigration();
      }
    }
    restorePilotKeys();
    // A private pipe is session-only unless the local user explicitly opts in.
    if (
      mac &&
      pilotProfile() &&
      process.argv.includes("--inkling-key-stdin") &&
      !process.stdin.isTTY
    ) {
      otherVisionKey = require("./inkling").sessionKey(
        activeVision(),
        fs.readFileSync(0, "utf8"),
      );
      if (!otherVisionKey) return app.exit(1);
      if (process.argv.includes("--remember-inkling")) {
        try {
          accounts.put(
            config,
            accounts.vision(activeVision()),
            otherVisionKey,
            true,
            safeStorage,
          );
          accounts.write(configPath, config);
        } catch {
          return app.exit(2);
        }
      }
      config.autoListen = false;
      process.stdout.write("Inkling session ready\n");
    }
    if (
      mac &&
      config.provider === "deepseek" &&
      process.argv.includes("--ohmycdn-key-stdin") &&
      !process.stdin.isTTY
    ) {
      const secret = fs.readFileSync(0, "utf8").trim();
      if (secret && !/\s/.test(secret) && secret.length <= 4096) {
        if (gatewayTask() && activeVision().base === routes.gatewayLine("cdn"))
          otherVisionKey = secret;
        if (
          accounts.currentVoice(config)?.host === "gateway" &&
          (config.gatewayLine || "cdn") === "cdn"
        )
          gatewaySpeechKey = secret;
        config.autoListen = false;
      }
    }
    locale = language(config.interfaceLanguage);
    if (!startupAccess) preloadKey();
    session.defaultSession.setDisplayMediaRequestHandler(
      async (req, callback) => {
        if (req.frame !== bar.webContents.mainFrame) return callback({});
        try {
          const sources = await desktopCapturer.getSources({
            types: ["screen"],
            thumbnailSize: { width: 0, height: 0 },
          });
          const video =
            sources.find((s) => s.display_id === String(primary().id)) ||
            (sources.length === 1 ? sources[0] : null);
          callback(video ? { video } : {});
        } catch {
          callback({});
        }
      },
    );
    overlay = windowFor("overlay", { focusable: false, ...primary().bounds });
    overlay.setIgnoreMouseEvents(true);
    if (windows) overlay.setContentProtection(true);
    bar = windowFor("bar", {
      ...compact,
      ...(mac ? { type: "panel", acceptFirstMouse: true } : {}),
    });
    if (windows) bar.setContentProtection(true);
    // Keep editing shortcuts within the active settings panel.
    if (mac)
      bar.webContents.on("before-input-event", (event, input) => {
        if (
          !showingSettings ||
          input.type !== "keyDown" ||
          !input.meta ||
          input.isComposing ||
          input.alt ||
          input.control ||
          input.shift
        )
          return;
        const action = new Map([
          ["KeyV", "paste"],
          ["KeyC", "copy"],
          ["KeyX", "cut"],
          ["KeyA", "selectAll"],
        ]).get(input.code);
        if (!action) return;
        event.preventDefault();
        bar.webContents[action]();
      });
    visibility = new Visibility(bar, barFocused);
    position(compact.height);
    if (embedded) bar.webContents.once("did-finish-load", () => tellWorkbench({ type: "ready" }));
    if (hiddenTest) return;
    if (process.platform === "win32")
      stopActiveWatch = watchActiveWindow(bar, () => {
        previous = driver.active();
      });
    const toggle = () => {
      if (
        windows &&
        (busy ||
          live?.pilot?.pending ||
          suspended?.pending ||
          questions.pending)
      ) {
        // Repeated activation while composing must never cancel a task.
        show();
      } else if (barFocused()) hideBar();
      else show();
    };
    shortcut = globalShortcut.register("Control+Space", toggle)
      ? "Ctrl + Space"
      : globalShortcut.register("Alt+Space", toggle)
        ? "Alt + Space"
        : tr("Tray only");
    tray = new Tray(
      nativeImage
        .createFromPath(path.join(__dirname, "../assets/tray.png"))
        .resize({ width: 18, height: 18 }),
    );
    tray.setToolTip(appTitle);
    if (supportsPilot) {
      const { TaskStatus } = require("./task-status");
      taskStatus = new TaskStatus(
        windows
          ? {
              isDestroyed: () => tray.isDestroyed(),
              setTitle: (title) =>
                tray.setToolTip(appTitle + (title ? " · " + title : "")),
            }
          : tray,
        tr,
        config.showTaskStatus !== false,
      );
    }
    updateTrayMenu();
    // macOS opens the native context menu. Focusing the bar would interrupt a task.
    if (!mac) tray.on("click", show);
    if (windows)
      powerMonitor.on("lock-screen", () => {
        // Drop the transport, input, pending plan and captured images. Keep a
        // text-only checkpoint for an explicit resume after unlocking.
        stop("", !!(live?.pilot?.pending || suspended?.pending));
      });
    app.on("activate", show);
    app.on("second-instance", (_, argv) => {
      if (argv.includes("--stop")) {
        stop();
        if (!bar.isDestroyed()) bar.hide();
      } else {
        show();
        if (mac && argv.includes("--request-desktop-access"))
          ui("desktopPermissions", true);
      }
    });
    const refreshDisplay = () => {
      if (bar.isDestroyed()) return;
      displayRevision++;
      guard.takeFrame(); // Never reuse an image cached under the previous layout.
      position(bar.getBounds().height);
    };
    screen.on("display-metrics-changed", refreshDisplay);
    screen.on("display-added", refreshDisplay);
    screen.on("display-removed", refreshDisplay);
    bar.once("ready-to-show", show);
    bar.on("closed", () => {
      cleanup();
      app.quit();
    });
  });
let savingHistory = false;
app.on("before-quit", (event) => {
  if (savingHistory) return;
  const flushHistory = journal?.durable && journal.rows.length;
  if (!flushHistory && !conversation?.settings.restore) return;
  event.preventDefault();
  savingHistory = true;
  live?.pilot?.pause();
  conversation?.cancelBackground();
  journal?.finish("interrupted");
  Promise.race([
    Promise.allSettled([
      flushHistory && journal.flush(),
      conversation?.writing,
    ]),
    delay(1200),
  ]).finally(() => app.quit());
});
app.on("will-quit", () => {
  cleanup();
  globalShortcut.unregisterAll();
});
