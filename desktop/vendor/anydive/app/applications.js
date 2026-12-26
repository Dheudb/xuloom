const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const { promisify } = require("node:util");
const run = promisify(require("node:child_process").execFile);

function normalize(name) {
  if (
    typeof name !== "string" ||
    name.length > 160 ||
    /[\\/:\p{Cc}\p{Cf}]/u.test(name)
  )
    return "";
  return name
    .normalize("NFKC")
    .trim()
    .replace(/\.app$/i, "")
    .replace(/\s+/gu, " ")
    .toLowerCase();
}
class Catalog {
  constructor(entries = []) {
    this.names = new Map();
    for (const entry of entries) {
      for (const name of entry.names) {
        const key = normalize(name);
        if (!key || key.startsWith("-")) continue;
        if (!this.names.has(key)) this.names.set(key, entry);
        else if (this.names.get(key)?.path !== entry.path)
          this.names.set(key, null);
      }
    }
  }
  find(name) {
    return this.names.get(normalize(name));
  }
  require(name) {
    const match = this.find(name);
    if (match === null) throw Error("Ambiguous application: " + name);
    if (!match) throw Error("Unsupported app");
    return match;
  }
}
const installed = new Catalog();

async function files(dir, extension, depth) {
  const list = await fs.readdir(dir, { withFileTypes: true }).catch(() => []);
  const result = [];
  for (const e of list) {
    if (e.name.startsWith(".") || e.isSymbolicLink()) continue;
    const file = path.join(dir, e.name);
    if (e.name.toLowerCase().endsWith(extension)) {
      if (extension === ".app" ? e.isDirectory() : e.isFile())
        result.push(file);
    } else if (depth && e.isDirectory() && !e.name.includes("."))
      result.push(...(await files(file, extension, depth - 1)));
  }
  return result;
}
function macReader() {
  const lib = require("koffi").load(
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation",
  );
  const bind = (s) => lib.func(s);
  const makeData = bind("void *CFDataCreate(void *,const void *,long)");
  const parse = bind(
    "void *CFPropertyListCreateWithData(void *,void *,long,void *,void *)",
  );
  const get = bind("void *CFDictionaryGetValue(void *, void *)");
  const str = bind(
    "void *CFStringCreateWithCString(void *, const char *, uint32_t)",
  );
  const copy = bind("bool CFStringGetCString(void *,void *,long,uint32_t)");
  const type = bind("unsigned long CFGetTypeID(void *)");
  const stringType = bind("unsigned long CFStringGetTypeID(void)")();
  const dictType = bind("unsigned long CFDictionaryGetTypeID(void)")();
  const release = bind("void CFRelease(void *)");
  const utf8 = 0x08000100;
  const lookup = (dict, key) => {
    if (!dict || type(dict) !== dictType) return null;
    const k = str(null, key, utf8);
    const value = get(dict, k);
    release(k);
    return value;
  };
  const languages = new Set(["en", "zh-Hans", "zh_CN", "zh-Hant", "zh_TW"]);
  const locale = new Intl.Locale(
    Intl.DateTimeFormat().resolvedOptions().locale,
  );
  for (const id of [
    locale.language,
    locale.baseName,
    locale.baseName.replaceAll("-", "_"),
  ])
    languages.add(id);
  async function read(file, table = false) {
    const raw = await fs.readFile(file).catch(() => null);
    if (!raw?.length || raw.length > 4 * 1024 * 1024) return [];
    const data = makeData(null, raw, raw.length);
    const plist = parse(null, data, 0, null, null);
    release(data);
    if (!plist) return [];
    const names = [];
    try {
      for (const dict of table
        ? [...languages].map((lang) => lookup(plist, lang))
        : [plist]) {
        for (const key of ["CFBundleDisplayName", "CFBundleName"]) {
          const value = lookup(dict, key);
          if (!value || type(value) !== stringType) continue;
          const buf = Buffer.alloc(1024);
          if (copy(value, buf, buf.length, utf8))
            names.push(buf.toString("utf8", 0, buf.indexOf(0)));
        }
      }
    } finally {
      release(plist);
    }
    return names;
  }
  return async (file) => {
    const dir = path.join(file, "Contents", "Resources");
    const resources = await fs.readdir(dir).catch(() => []);
    const sources = [read(path.join(file, "Contents", "Info.plist"))];
    if (resources.includes("InfoPlist.loctable"))
      sources.push(read(path.join(dir, "InfoPlist.loctable"), true));
    for (const lang of languages)
      if (resources.includes(lang + ".lproj"))
        sources.push(
          read(path.join(dir, lang + ".lproj", "InfoPlist.strings")),
        );
    return [...new Set((await Promise.all(sources)).flat())];
  };
}
async function discover(
  platform = process.platform,
  env = process.env,
  home = os.homedir(),
) {
  if (platform === "win32") return new Catalog([]);
  const mac = platform === "darwin";
  const extension = mac ? ".app" : ".desktop";
  const roots = mac
    ? ["/Applications", "/System/Applications", path.join(home, "Applications")]
    : [
        env.XDG_DATA_HOME || path.join(home, ".local/share"),
        ...(env.XDG_DATA_DIRS || "/usr/local/share:/usr/share").split(":"),
      ]
        .filter((p) => path.isAbsolute(p))
        .map((root) => path.join(root, "applications"));
  const read = mac ? macReader() : null;
  const entries = [];
  for (const root of roots) {
    for (const file of await files(root, extension, mac ? 1 : 4)) {
      const names = [path.basename(file).slice(0, -extension.length)];
      if (mac) names.push(...(await read(file)));
      if (!mac) {
        const source = await fs.readFile(file, "utf8").catch(() => "");
        const section =
          source.split(/^\[Desktop Entry\]\s*$/m)[1]?.split(/^\[/m)[0] || "";
        if (
          !/^Type=Application\s*$/m.test(section) ||
          /^(?:Hidden|NoDisplay)=true\s*$/m.test(section)
        )
          continue;
        for (const m of section.matchAll(/^Name(?:\[[^\]]+\])?=(.+)$/gm))
          names.push(m[1]);
      }
      entries.push({ path: file, names });
    }
  }
  return new Catalog(entries);
}
async function refresh() {
  const catalog = await discover();
  installed.names = catalog.names;
}
async function launch(entry, document) {
  if (process.platform === "win32")
    throw Error("Windows requires visual input.");
  const stat = await fs.lstat(entry.path);
  if (stat.isSymbolicLink()) throw Error("Application changed. Try again.");
  if (process.platform === "darwin") {
    await run(
      "/usr/bin/open",
      ["-a", entry.path, ...(document ? [document] : [])],
      { timeout: 10000 },
    );
  } else if (process.platform === "linux") {
    await run("gio", ["launch", entry.path, ...(document ? [document] : [])], {
      timeout: 10000,
    });
  }
}
module.exports = { Catalog, installed, normalize, refresh, launch, discover };
