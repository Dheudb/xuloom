const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path");
const { initializeEdition, requireMethod } = require("../electron/edition.cjs");
const profiles = JSON.parse(fs.readFileSync(path.resolve(__dirname, "../../xuloom/editions.json"), "utf8"));

test("Core and Full share one capability manifest and ordinary commands remain", () => {
  assert.equal(profiles.core.command, "xuloom-core");
  assert.equal(profiles.full.command, "xuloom");
  assert(profiles.core.tools.includes("agent_tool"));
  assert(!profiles.core.tools.includes("media_tool"));
  assert(profiles.core.disabledCommands.includes("scaling"));
});

test("Core rejects optional built-in RPC before routing but keeps extension namespaces", () => {
  const core = { id: "core", ...profiles.core };
  for (const method of ["scaling.config", "media.models", "remote.profiles", "agents.pipeline", "computerUse.get"]) {
    assert.throws(() => requireMethod(core, method), /Core/);
    assert.doesNotThrow(() => requireMethod({ id: "full", ...profiles.full }, method));
  }
  for (const method of ["prompt", "config.get", "agents.cancel", "mcp.list", "media.read", "custom_extension.invoke"]) assert.doesNotThrow(() => requireMethod(core, method));
});

test("Core bootstrap uses separate configuration/data and leaves explicit test paths intact", () => {
  const keys = ["XULOOM_EDITION", "XULOOM_CONFIG_DIR", "XULOOM_DATA_DIR", "XULOOM_USER_DATA"];
  const saved = Object.fromEntries(keys.map(key => [key, process.env[key]]));
  try {
    for (const key of keys) delete process.env[key];
    process.env.XULOOM_EDITION = "core";
    process.env.XULOOM_DATA_DIR = "explicit-core-data";
    const product = initializeEdition({ isPackaged: false, getPath: name => path.join("fake-profile", name) });
    assert.equal(product.name, "Xuloom Core");
    assert(process.env.XULOOM_CONFIG_DIR.endsWith(".xuloom-core"));
    assert.equal(process.env.XULOOM_DATA_DIR, "explicit-core-data");
    assert(process.env.XULOOM_USER_DATA.endsWith("XuloomCore"));
  } finally {
    for (const key of keys) if (saved[key] === undefined) delete process.env[key]; else process.env[key] = saved[key];
  }
});

test("Core dataDirectory matches Python per-OS conventions across Windows, macOS and Linux", () => {
  const { dataDirectory } = require("../electron/workspace.cjs");
  assert.equal(
    dataDirectory({ platform: "win32", home: "C:\\Users\\alice", env: {}, edition: "core" }),
    "C:\\Users\\alice\\AppData\\Local\\XuloomCore",
  );
  assert.equal(
    dataDirectory({ platform: "win32", home: "C:\\Users\\alice", env: { LOCALAPPDATA: "D:\\Local" }, edition: "core" }),
    "D:\\Local\\XuloomCore",
  );
  assert.equal(
    dataDirectory({ platform: "darwin", home: "/Users/alice", env: {}, edition: "core" }),
    "/Users/alice/Library/Application Support/XuloomCore",
  );
  assert.equal(
    dataDirectory({ platform: "linux", home: "/home/alice", env: {}, edition: "core" }),
    "/home/alice/.local/share/xuloom-core",
  );
  assert.equal(
    dataDirectory({ platform: "linux", home: "/home/alice", env: { XDG_DATA_HOME: "/data/xdg" }, edition: "core" }),
    "/data/xdg/xuloom-core",
  );
});
