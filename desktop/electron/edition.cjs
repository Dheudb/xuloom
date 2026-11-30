const fs = require("node:fs"), path = require("node:path");
const { dataDirectory } = require("./workspace.cjs");

function initializeEdition(app) {
  const metadata = JSON.parse(fs.readFileSync(path.join(__dirname, "../package.json"), "utf8"));
  const id = metadata.edition || process.env.XULOOM_EDITION || "full";
  const file = app.isPackaged ? path.join(process.resourcesPath, "python/Lib/site-packages/xuloom/editions.json")
    : path.resolve(__dirname, "../../xuloom/editions.json");
  const profiles = JSON.parse(fs.readFileSync(file, "utf8"));
  if (!profiles[id]) throw new Error("Unknown Xuloom edition");
  process.env.XULOOM_EDITION = id;
  if (id === "core") {
    process.env.XULOOM_CONFIG_DIR ||= path.join(app.getPath("home"), profiles[id].configurationDirectory);
    process.env.XULOOM_DATA_DIR ||= dataDirectory({ home: app.getPath("home"), env: process.env, edition: "core" });
    process.env.XULOOM_USER_DATA ||= path.join(app.getPath("appData"), "XuloomCore");
  }
  return { id, ...profiles[id] };
}

function requireMethod(product, method) {
  if (product.allowedRpcMethods?.includes(method)) return;
  if (product.blockedRpcPrefixes.some(prefix => method.startsWith(prefix)) || product.id === "core" && ["computerUse.get", "computerUse.set", "agents.pipeline", "task.readiness", "browser.capture"].includes(method))
    throw new Error("This capability is not included in Xuloom Core");
}

module.exports = { initializeEdition, requireMethod };
