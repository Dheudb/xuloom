// Stage upstream resources and the locked production dependency graph only.
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const source = path.resolve(__dirname, "../vendor/anydive");
const target = path.join(path.resolve(process.argv[2]), "vendor/anydive");
if (fs.existsSync(target)) throw Error("Expected an empty AnyDive destination");
fs.mkdirSync(target, { recursive: true });
for (const item of ["app", "assets", "docs", "LICENSE", "NOTICE.md", "NOTICE_zh.md", "SECURITY_zh.md", "package.json", "package-lock.json"])
  fs.cpSync(path.join(source, item), path.join(target, item), { recursive: true });
const cli = process.env.npm_execpath || path.join(path.dirname(process.execPath), "node_modules/npm/bin/npm-cli.js");
execFileSync(process.execPath, [cli, "ci", "--omit=dev", "--legacy-peer-deps", "--ignore-scripts", "--prefer-offline", "--no-audit", "--no-fund"], {
  cwd: target, stdio: "inherit", windowsHide: true,
});
const resolve = require("node:module").createRequire(path.join(target, "package.json"));
for (const name of ["koffi", "ws", "tesseract-wasm", "onnxruntime-web", "@tesseract.js-data/eng"])
  if (!resolve.resolve(name).startsWith(target + path.sep)) throw Error("Incomplete AnyDive dependencies");
resolve("koffi");
