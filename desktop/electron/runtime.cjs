const fs = require("node:fs");
const path = require("node:path");

function resolveEnginePython({
  packaged,
  resourcesPath,
  projectRoot,
  env = process.env,
  platform = process.platform,
}) {
  if (packaged) {
    const executable = path.join(resourcesPath, "python", ...(platform === "win32" ? ["python.exe"] : ["bin", "python3"]));
    if (!fs.existsSync(executable))
      throw new Error("应用内置运行时缺失，请重新解压完整的 Xuloom 程序包。");
    return executable;
  }
  if (env.XULOOM_PYTHON) return env.XULOOM_PYTHON;
  for (const directory of [".venv", ".venv-mcp"]) {
    const executable = path.join(
      projectRoot,
      directory,
      process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
    );
    if (fs.existsSync(executable)) return executable;
  }
  return "python";
}
function editionManifestPath({packaged, resourcesPath, platform=process.platform}) {
  if (!packaged) return path.resolve(__dirname, '../../xuloom/editions.json');
  return path.join(resourcesPath, platform === 'win32' ? 'python/Lib/site-packages/xuloom/editions.json' : 'app/editions.json');
}
module.exports = { resolveEnginePython, editionManifestPath };
