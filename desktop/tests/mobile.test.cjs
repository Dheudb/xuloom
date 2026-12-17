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
async function fixture(t) {
  let port;
  const calls = [];
  const server = new MobileServer({
    changed() {},
    tunnel: async local => { port = local; return origin; },
    dispatch: async request => { calls.push(request); return { ok: true }; },
  });
  t.after(() => server.stop());
  await server.start(["one"]);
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
