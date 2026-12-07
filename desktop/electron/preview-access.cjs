const fs = require("node:fs"), path = require("node:path");
const READ_METHODS = new Set(["files.reference", "files.read", "files.list", "files.image", "files.documentInfo", "files.documentPage", "files.mediaInfo", "files.mediaChunk", "files.htmlInfo", "files.htmlChunk"]);

function previewParams(source, method, params) {
  const result = { ...params };
  delete result._preview_root; // The renderer cannot manufacture host authorization.
  if (!READ_METHODS.has(method) || typeof params.path !== "string") return result;
  if (method === "files.reference" && !params.basePath && !path.isAbsolute(params.path) && source.previewBase
      && !fs.existsSync(path.resolve(source.project, params.path))) {
    result.path = path.resolve(source.previewBase, params.path);
  }
  if (!path.isAbsolute(result.path)) return result;
  let target;
  try { target = fs.realpathSync(result.path); } catch { return result; }
  for (const root of source.previewRoots || []) {
    const relative = path.relative(root, target);
    if (relative === "" || !relative.startsWith(".." + path.sep) && relative !== ".." && !path.isAbsolute(relative)) {
      result.path = target;
      result._preview_root = root;
      break;
    }
  }
  return result;
}

async function authorizePreview(source, requested, confirm) {
  if (source.remote) throw new Error("远端路径请在远端工作区内预览");
  if (typeof requested !== "string" || !requested || requested.includes("\0") || /^(?:\\\\|\/\/)/.test(requested)) throw new Error("请选择本机文件或目录");
  const target = fs.realpathSync(path.resolve(source.project, requested));
  const root = fs.statSync(target).isDirectory() ? target : path.dirname(target);
  if (!await confirm(root)) return { cancelled: true };
  source.previewRoots ||= new Set();
  source.previewRoots.add(root);
  source.previewBase = root; // Runtime-only, bound to this session transport.
  return { path: target, directory: fs.statSync(target).isDirectory() };
}

module.exports = { previewParams, authorizePreview };
