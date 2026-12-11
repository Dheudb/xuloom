const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { resolveEnginePython } = require("../electron/runtime.cjs");

test("portable app uses its runtime and ignores developer/system overrides", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "xuloom-runtime-test-"));
  try {
    const executable = path.join(root, "python/python.exe");
    fs.mkdirSync(path.dirname(executable), { recursive: true });
    fs.writeFileSync(executable, "fixture");
    assert.equal(
      resolveEnginePython({
        packaged: true,
        platform: "win32",
        resourcesPath: root,
        projectRoot: "missing",
        env: { XULOOM_PYTHON: "missing-system-python" },
      }),
      executable,
    );
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("missing portable runtime reports a damaged package without a system fallback", () => {
  assert.throws(
    () =>
      resolveEnginePython({
        packaged: true,
        platform: "win32",
        resourcesPath: path.join(os.tmpdir(), "xuloom-missing-runtime"),
        env: { XULOOM_PYTHON: "python" },
      }),
    /内置运行时缺失/,
  );
});

test("source development retains an explicit interpreter override", () => {
  assert.equal(
    resolveEnginePython({
      packaged: false,
      projectRoot: "/unused",
      env: { XULOOM_PYTHON: "developer-python" },
    }),
    "developer-python",
  );
});

test("Linux portable runtime is bundled and never falls back to system Python", () => {
  const root=fs.mkdtempSync(path.join(os.tmpdir(),"xuloom-linux-runtime-"));
  try {
    const executable=path.join(root,"python/bin/python3");
    fs.mkdirSync(path.dirname(executable),{recursive:true});fs.writeFileSync(executable,"fixture");
    assert.equal(resolveEnginePython({packaged:true,platform:"linux",resourcesPath:root,env:{XULOOM_PYTHON:"system-python"}}),executable);
  } finally {fs.rmSync(root,{recursive:true,force:true});}
});

test("Linux edition metadata does not assume the Windows Python layout", () => {
  const {editionManifestPath}=require('../electron/runtime.cjs');
  assert.equal(editionManifestPath({packaged:true,resourcesPath:'/app/resources',platform:'linux'}),path.join('/app/resources','app','editions.json'));
  assert.equal(editionManifestPath({packaged:true,resourcesPath:'/app/resources',platform:'win32'}),path.join('/app/resources','python/Lib/site-packages/xuloom/editions.json'));
});
