const fs = require("node:fs");
const path = require("node:path");

function signingIdentity(env, dist) {
  if (env.ANYDIVE_SIGN_IDENTITY) return env.ANYDIVE_SIGN_IDENTITY;
  const file = path.join(dist, ".anydive-identity");
  return fs.existsSync(file) ? fs.readFileSync(file, "utf8").trim() : "";
}

function applyEnvironment(env) {
  // Keep the upstream Studio settings explicit. Local values take priority.
  for (const [source, target] of [
    ["OPENSKY_MODEL", "ANYDIVE_MODEL"],
    ["OPENSKY_STUDIO_PORT", "ANYDIVE_STUDIO_PORT"],
    ["OPENSKY_OLLAMA_PORT", "ANYDIVE_OLLAMA_PORT"],
    ["OPENSKY_WHISPER_PORT", "ANYDIVE_WHISPER_PORT"],
    ["OPENSKY_MINICPM_PORT", "ANYDIVE_MINICPM_PORT"],
  ]) {
    if (env[source] !== undefined) env[target] ??= env[source];
  }
  if (
    env.ANYDIVE_CUSTOM_API_KEY === undefined &&
    env.ANYDIVE_CUSTOM_BASE_URL === undefined &&
    env.OPENSKY_CUSTOM_API_KEY &&
    env.OPENSKY_CUSTOM_BASE_URL
  ) {
    env.ANYDIVE_CUSTOM_API_KEY = env.OPENSKY_CUSTOM_API_KEY;
    env.ANYDIVE_CUSTOM_BASE_URL = env.OPENSKY_CUSTOM_BASE_URL;
  }
}

function useExistingStorage(
  app,
  platform = process.platform,
  env = process.env,
) {
  if (!app.isPackaged) return;
  const current = app.getPath("userData");
  const former = path.join(path.dirname(current), "Anydive");
  const saved = (dir) => fs.existsSync(path.join(dir, "preferences.json"));
  let dir = current;
  if (!saved(current) && saved(former)) {
    dir = former;
    app.setPath("userData", dir);
  }
  if (platform !== "darwin") return;
  // The marker contains no service name. An override applies only to
  // migrated profiles, before Electron initializes secure storage.
  let name;
  if (fs.existsSync(path.join(dir, ".legacy-storage")))
    name = env.ANYDIVE_LEGACY_KEYCHAIN_NAME?.trim();
  else if (
    saved(dir) &&
    path.basename(fs.realpathSync.native(dir)) === "Anydive"
  )
    name = "Anydive";
  if (!name) return;
  app.setName(name);
  app.once("ready", () => app.setName("AnyDive"));
}

module.exports = { applyEnvironment, useExistingStorage, signingIdentity };
