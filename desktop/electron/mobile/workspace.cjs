const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { projectKey } = require("../catalog.cjs");

const key = dir => createHash("sha256").update(projectKey(dir)).digest("hex").slice(0, 32);
function locations(snapshot, defaults) {
  const projects = new Map(), roots = new Map();
  function add(dir, name, project = false) {
    if (!dir || !path.isAbsolute(dir) || /^[/\\]{2}/.test(dir)) return;
    const id = key(dir), item = { id, path: dir, name };
    if (project) projects.set(id, item);
    if (!roots.has(id)) roots.set(id, item);
  }
  add(defaults.directory, "默认工作目录");
  for (const dir of defaults.extra) add(dir, path.basename(dir) || dir);
  for (const p of snapshot.projects) {
    if (!p.remote && !p.archived && !p.error) add(p.path, p.name, true);
  }
  return { projects, roots };
}

function component(name) {
  return typeof name === "string" && !/^chat-[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(name) && name.length > 0 && name.length <= 255 &&
    !/^[. ]|[. ]$|[<>:"/\\|?*\x00-\x1f]|^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(\.|$)/i.test(name);
}

// Accept only a root from the desktop catalog and visible child directory names.
async function resolveFolder(roots, request) {
  const root = roots.get(request.root);
  if (!root || !Array.isArray(request.parts) || request.parts.length > 64 || !request.parts.every(component))
    throw Error("Invalid location");
  let dir = root.path;
  for (const part of ["", ...request.parts]) {
    if (part) dir = path.join(dir, part);
    const stat = await fs.promises.lstat(dir);
    if (stat.isSymbolicLink() || !stat.isDirectory() ||
        projectKey(await fs.promises.realpath(dir)) !== projectKey(dir)) throw Error("Invalid directory");
  }
  return dir;
}

async function browse(roots, request) {
  const dir = await resolveFolder(roots, request);
  const folders = [];
  for await (const entry of await fs.promises.opendir(dir)) {
    if (entry.isDirectory() && !entry.isSymbolicLink() && component(entry.name)) folders.push(entry.name);
    if (folders.length === 2000) break;
  }
  const collator = new Intl.Collator("zh-CN", { numeric: true });
  return { folders: folders.sort(collator.compare), capped: folders.length === 2000 };
}

async function createChat(catalog, snapshot, locations, request, valid) {
  let dir;
  if (request.action === "newProject") {
    const { name, createFolder } = request;
    dir = await resolveFolder(locations.roots, request);
    if (!valid()) throw Error("Expired");
    if (createFolder) {
      if (!component(name)) return { error: "请使用有效的文件夹名称。" };
      dir = path.join(dir, name);
      if (fs.existsSync(dir)) return { error: "同名目录已存在。请进入该目录并选择使用当前文件夹。" };
      fs.mkdirSync(dir);
    }
    if (snapshot.projects.some(p => projectKey(p.path) === projectKey(dir)))
      return { error: "这个文件夹已关联项目，请直接在原项目中新建对话。已归档的项目需先在电脑上恢复。" };
    dir = catalog.addProject(dir, name);
  } else if (request.project) {
    dir = locations.projects.get(request.project)?.path;
    if (!dir) return { error: "项目不可用，请重新选择。" };
  }
  const row = dir ? catalog.create(dir) : catalog.createStandalone(locations.directory);
  return { created: row.id };
}
module.exports = { locations, browse, createChat, key };
