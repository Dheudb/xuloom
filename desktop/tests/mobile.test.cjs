const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const http = require("node:http");
const { MobileServer } = require("../electron/mobile/server.cjs");

const origin = "https://phone.example.test";
function packet(key, value) {
  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv("aes-256-gcm", key, iv);
  cipher.setAAD(Buffer.from("request " + origin));
  return Buffer.concat([iv, cipher.update(JSON.stringify(value)), cipher.final(), cipher.getAuthTag()]);
}
async function fixture(t, ids = ['one']) {
  let port;
  const calls = [];
  const server = new MobileServer({
    changed() {}, check: async () => {},
    tunnel: async local => { port = local; return origin; },
    dispatch: async request => { calls.push(request); return { ok: true }; },
  });
  t.after(() => server.stop());
  await server.start(ids);
  function post(body, headers = {}, path = "/control") {
    return new Promise((resolve, reject) => {
      const req = http.request({ hostname: "127.0.0.1", port, path, method: "POST",
        headers: { host: new URL(origin).host, origin, "content-type": "application/octet-stream", ...headers } },
      res => { res.resume(); res.once("end", () => resolve(res.statusCode)); });
      req.on("error", reject);
      req.end(body);
    });
  }
  const key = crypto.randomBytes(32);
  const qr = Buffer.from(new URL(server.status().url).hash.slice(1), "base64url");
  const pair = packet(qr, { action: "pair", key: key.toString("hex") });
  return { server, post, key, pair, calls };
}

test("QR is one-use, encrypted, origin bound and requires local consent", async t => {
  const { server, key, post, pair, calls } = await fixture(t);
  assert.equal(await post(pair, { origin: "https://attacker.invalid" }), 403);
  assert.equal(await post(pair, { host: "localhost" }), 403);
  assert.equal(await post(pair, {}, "/rpc"), 403);
  assert.equal(await post(Buffer.alloc(36001)), 413);
  const damaged = Buffer.from(pair);
  damaged[12] ^= 1;
  assert.equal(await post(damaged), 403);
  assert.equal(await post(pair), 200);
  assert.equal(server.status().url, undefined);
  assert.equal(await post(pair), 403);
  assert.throws(() => server.approve("wrong"));
  assert.equal(await post(packet(key, { action: "state" })), 200);
  assert.equal(await post(packet(key, { action: "stop" })), 403);
  assert.equal(calls.length, 0);
  server.approve(server.status().code);
  assert.equal(await post(packet(key, { action: "state", session: "other" })), 200);
  assert.deepEqual(calls[0], { action: "state", session: "one", ids: ["one"] });
  server.stop();
  assert.equal(server.status().phase, "off");
  await assert.rejects(post(pair));
});

test("remote command scope, method and replay restrictions", async t => {
  const { server, key, post, pair, calls } = await fixture(t);
  await post(pair);
  server.approve(server.status().code);
  const body = { challenge: server.current.challenge, revision: "a", action: "send", session: "one", text: "hello" };
  for (const bad of [{ session: "two" }, { action: "config.save" }, { action: "permissions.set" },
    { action: "respond", requestId: "a", answer: "always" }, { text: " " }, { challenge: "bad" }]) {
    assert.equal(await post(packet(key, { ...body, ...bad })), 409);
  }
  assert.equal(calls.length, 0);
  const send = packet(key, { ...body, attachments: ["file"], mode: "full" });
  assert.equal(await post(send), 200);
  assert.equal(await post(send), 409);
  assert.deepEqual(calls, [{ action: "send", session: "one", ids: ["one"], revision: "a", text: "hello" }]);
  server.current.expires = 0;
  assert.equal(await post(packet(key, { action: "state" })), 403);
});

test("a tunnel announcement cannot issue a QR until the HTTPS route is verified", async t => {
  const seen = [];
  const server = new MobileServer({
    changed(status) { seen.push(status); },
    funnel: async () => origin,
    check: async (address, marker) => {
      assert.equal(address, origin);
      assert.notEqual(marker, server.current.key.toString("base64url"));
      throw Error("route unavailable");
    },
  });
  t.after(() => server.stop());
  await server.start(["one"], "", true);
  assert.deepEqual(seen.map(s => s.phase), ["starting", "checking", "off"]);
  assert.equal(server.status().error, "route unavailable");
  assert(!seen.some(s => s.url));
});

test("fixed Funnel uses the connected device and never overrides Serve configuration", () => {
  const { funnelOrigin } = require("../electron/mobile/access.cjs");
  const status = { BackendState: "Running", Self: { Online: true, DNSName: "pc.example.ts.net." } };
  assert.equal(funnelOrigin(status, {}), "https://pc.example.ts.net");
  assert.throws(() => funnelOrigin(status, { Web: { private: {} } }));
  assert.throws(() => funnelOrigin({ ...status, BackendState: "NoState" }, {}));
  assert.throws(() => funnelOrigin({ ...status, Self: { Online: true, DNSName: "pc.ts.net.bad" } }, {}));
});

test("consent check works without waiting for the renderer, even with more than eight chats", async t => {
  const ids = Array.from({ length: 120 }, (_, i) => "chat-" + i);
  const { post, pair, server, calls, key } = await fixture(t, ids);
  assert.equal(await post(pair), 200);
  const check = () => post(packet(key, { action: "check" }));
  assert.equal(await check(), 200);
  server.approve(server.status().code);
  assert.equal(await check(), 200);
  assert.equal(server.status().synced, false);
  assert.equal(calls.length, 0);
  assert.equal(await post(packet(key, { action: "state", session: "chat-119", synced: true })), 200);
  assert.equal(server.status().synced, true);
  assert.equal(calls[0].session, "chat-119");
});

test("catalog scope covers unloaded sides but excludes SSH, archives and unreadable records", () => {
  const { localRows } = require("../electron/mobile/desktop.cjs");
  const rows = localRows({ standalone: [{ id: "solo" }, { id: "hidden", archived: true }], projects: [
    { name: "Local", open: false, sessions: [{ id: "main" }, { id: "side", sideParent: "parent" }, { id: "broken", error: "error" }] },
    { archived: true, sessions: [{ id: "archived" }] },
    { remote: {}, sessions: [{ id: "remote" }] },
  ] });
  assert.deepEqual([...rows.keys()], ["solo", "main", "side"]);
  assert.equal(rows.get("side").sideParent, "parent");
});

test("workspace includes new chats and keeps changed permissions revoked until re-pairing", async t => {
  const { createMobile } = require("../electron/mobile/desktop.cjs");
  const snapshot = () => ({ standalone: ["a","b"].map(id => ({ id, sessionId: id, permissionMode: "ask" })), projects: [] });
  const mobile = createMobile({ sessions: new Map(), snapshot, send() {} });
  t.after(() => mobile.stop());
  await mobile.invoke("mobile.start", { origin });
  assert.equal(mobile.invoke("mobile.status", {}).phase, "scan");
  const changed = snapshot();
  changed.standalone[0].permissionMode = "full";
  changed.standalone.push({ id: "new", sessionId: "new", permissionMode: "ask" });
  mobile.refresh(changed);
  assert.deepEqual(mobile.invoke("mobile.status", {}).ids, ["b", "new"]);
  changed.standalone[1].archived = true;
  mobile.refresh(changed);
  assert.deepEqual(mobile.invoke("mobile.status", {}).ids, ["new"]);
  changed.standalone.pop();
  mobile.refresh(changed);
  assert.deepEqual(mobile.invoke("mobile.status", {}).ids, []);
  assert.equal(mobile.invoke("mobile.status", {}).phase, "scan");
});

test("empty workspace accepts pairing and requires consent and a fresh challenge for project creation", async t => {
  const { server, key, post, pair, calls } = await fixture(t, []);
  await post(pair);
  const body = { action: "newProject", name: "Test", createFolder: true, root: "work", parts: [], challenge: server.current.challenge };
  assert.equal(await post(packet(key, body)), 403);
  assert.equal(await post(packet(key, { action: "folders" })), 403);
  server.approve(server.status().code);
  assert.equal(await post(packet(key, { action: "state" })), 200);
  assert.equal(calls.length, 0);
  assert.equal(await post(packet(key, body)), 200);
  assert.equal(await post(packet(key, body)), 409);
  assert.equal(calls.length, 1);
});

test("folder picker only lists directories within the shared tree", async t => {
  const fs = require("node:fs"), path = require("node:path"), os = require("node:os");
  const { locations, browse, createChat } = require("../electron/mobile/workspace.cjs");
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "mobile-folders-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const directory = path.join(dir, "allowed");
  fs.mkdirSync(directory);
  fs.mkdirSync(path.join(directory, "子目录"));
  fs.mkdirSync(path.join(directory, ".hidden"));
  fs.writeFileSync(path.join(directory, "file.txt"), "fixture");
  fs.symlinkSync(dir, path.join(directory, "outside"), "junction");
  const snapshot = { projects: [{ path: dir, archived: true }] };
  const places = locations(snapshot, { directory, extra: [] });
  assert.equal(places.roots.size, 1);
  const root = [...places.roots.keys()][0];
  assert.deepEqual((await browse(places.roots, { root, parts: [] })).folders, ["子目录"]);
  for (const part of ["outside", "file.txt", "..", ".hidden", "A/B", "a\\b", "C:", "CON", "foo."]) {
    await assert.rejects(browse(places.roots, { root, parts: [part] }));
  }
  await assert.rejects(browse(places.roots, { root: dir, parts: [] }));
  const request = { action: "newProject", root, parts: [], name: "子目录", createFolder: true };
  assert((await createChat({}, snapshot, places, request, () => true)).error);
  await assert.rejects(createChat({}, snapshot, places, { ...request, name: "new" }, () => false));
  assert(!fs.existsSync(path.join(directory, "new")));
});

test("phone history pages preserve a long answer and earlier messages without overlap", async () => {
  const { mobileHistory } = await import("../src/mobileHistory.ts");
  const messages = Array.from({length:80}, (_,i)=>({role:"user",text:String(i)}));
  messages.push({ role:"assistant", text:"🚀".repeat(18000)+"!" });
  let cursor, combined="";
  do {
    const page = mobileHistory(messages,cursor);
    assert(page.messages.length <= 36);
    for (const m of page.messages) assert(m.text.isWellFormed());
    combined = page.messages.map(m=>m.text).join("") + combined;
    cursor = page.before;
  } while (cursor);
  assert.equal(combined,messages.map(m=>m.text).join(""));
});

test("only main conversations enter navigation and side picker order matches desktop", () => {
  const { mobileConversations } = require("../electron/mobile/desktop.cjs");
  const owners = new Map([
    ["latest", { id:"latest", project:"a", sideParent:"p", created:20, updated:99, pinned:true }],
    ["orphan", { id:"orphan", project:"b", sideParent:"p", created:5 }],
    ["main", { id:"main", project:"a", sessionId:"p" }],
    ["first", { id:"first", project:"a", sideParent:"p", created:10 }],
  ]);
  const items = mobileConversations(owners);
  assert.deepEqual(items.map(item => item.id), ["main"]);
  assert.deepEqual(items[0].sides, ["first","latest"]);
  owners.delete("main");
  assert.deepEqual(mobileConversations(owners), []);
});
