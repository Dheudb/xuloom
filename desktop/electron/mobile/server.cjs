const http = require("node:http");
const path = require("node:path");
const fs = require("node:fs");
const crypto = require("node:crypto");
const { verify, openFunnel } = require("./access.cjs");
const { openTunnel } = require("./tunnel.cjs");

const assets = new Map(Object.entries({
  "index.html": "text/html; charset=utf-8", "app.js": "text/javascript", "app.css": "text/css",
  "manifest.webmanifest": "application/manifest+json", "192.png": "image/png", "512.png": "image/png",
}));
const random = () => crypto.randomBytes(32);
const secret = () => random().toString("base64url");
const headers = {
  "Cache-Control": "no-store, no-transform", "Referrer-Policy": "no-referrer",
  "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
  "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
  "Strict-Transport-Security": "max-age=31536000", "Cross-Origin-Resource-Policy": "same-origin",
};

// Authenticate the origin, direction and request nonce. Even a recorded command
// cannot run twice: mutations also consume the desktop's current challenge.
function unpack(key, bytes, origin) {
  const iv = bytes.subarray(0, 12);
  const decipher = crypto.createDecipheriv("aes-256-gcm", key, iv);
  decipher.setAAD(Buffer.from("request " + origin));
  decipher.setAuthTag(bytes.subarray(-16));
  const body = JSON.parse(Buffer.concat([decipher.update(bytes.subarray(12, -16)), decipher.final()]));
  return { body, reply(value) {
    const nonce = crypto.randomBytes(12);
    const cipher = crypto.createCipheriv("aes-256-gcm", key, nonce);
    cipher.setAAD(Buffer.concat([Buffer.from("reply " + origin), iv]));
    return Buffer.concat([nonce, cipher.update(JSON.stringify(value)), cipher.final(), cipher.getAuthTag()]);
  } };
}

function command(body, ids) {
  const { action, session, revision, text, model, requestId, answer } = body;
  if (!ids.includes(session) || typeof revision !== "string") return;
  const base = { action, session, revision };
  if (action === "stop") return base;
  if (["send", "append", "takeover"].includes(action) && typeof text === "string" && text.trim() && text.length <= 8000)
    return { ...base, text: text.trim() };
  if (action === "model" && typeof model === "string") return { ...base, model };
  if (action === "respond" && typeof requestId === "string" && ["allow", "deny"].includes(answer))
    return { ...base, requestId, answer };
}

class MobileServer {
  constructor({ dispatch, changed, tunnel = openTunnel, funnel = openFunnel, check = verify }) {
    this.dispatch = dispatch;
    this.changed = changed;
    this.tunnel = tunnel;
    this.funnel = funnel;
    this.check = check;
  }
  status() {
    const s = this.current;
    if (!s) return { phase: "off", error: this.error };
    return { phase: s.phase, ids: s.ids, origin: s.origin, expires: s.expires, setup: s.setup,
      url: s.phase === "scan" ? s.origin + "/#" + s.key.toString("base64url") : undefined,
      code: s.phase === "pending" ? s.code : undefined };
  }
  stop(reason = "") {
    const s = this.current;
    this.current = undefined;
    this.error = reason;
    if (s) {
      clearTimeout(s.timer);
      s.abort.abort();
      s.server.close();
      s.server.closeAllConnections();
      this.changed(this.status());
    }
  }
  phase(s, phase, lifetime) {
    clearTimeout(s.timer);
    s.expires = Date.now() + lifetime;
    s.timer = setTimeout(() => this.stop("连接到期，请重新开启。"), lifetime);
    s.phase = phase;
    this.changed(this.status());
  }
  approve(code) {
    const s = this.current;
    if (!s || s.phase !== "pending" || code !== s.code || Date.now() >= s.expires) throw Error("配对已失效");
    this.phase(s, "online", 8 * 3600000);
  }
  async start(ids, fixed, funnel = false) {
    if (this.current || (fixed && funnel) || !Array.isArray(ids) || !ids.length || ids.length > 8) throw Error("请先关闭已有连接并选择会话");
    let port = 0, origin;
    if (fixed) {
      const url = new URL(fixed);
      if (url.protocol !== "https:" || url.origin !== fixed || !url.hostname.includes(".")) throw Error("请填写 HTTPS 根域名");
      origin = url.origin;
      port = 18371;
    }
    const s = { ids, marker: secret(), key: random(), challenge: secret(), abort: new AbortController(), hits: 0, since: 0 };
    const server = s.server = http.createServer({ headersTimeout: 8000, requestTimeout: 12000 }, (req, res) => {
      res.setTimeout(20000, () => res.destroy());
      this.handle(s, req, res).catch(() => {
        if (!res.headersSent) res.writeHead(503, headers);
        res.end();
      });
    });
    server.maxConnections = 32;
    this.current = s;
    this.phase(s, "starting", funnel ? 180000 : 45000);
    try {
      await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen({ host: "127.0.0.1", port, signal: s.abort.signal }, resolve);
      });
      if (s !== this.current) return;
      const connect = funnel ? this.funnel : this.tunnel;
      s.origin = origin || await connect(server.address().port, s.abort.signal, reason => {
        if (this.current === s) this.stop(reason);
      }, setup => {
        if (this.current !== s) return;
        s.setup = setup;
        this.changed(this.status());
      });
      if (this.current !== s) return;
      s.setup = undefined;
      // A user-managed origin may be resolvable only on the phone's network.
      if (!origin) {
        this.phase(s, "checking", 35000);
        await this.check(s.origin, s.marker, s.abort.signal);
      }
      if (s === this.current) this.phase(s, "scan", 120000);
    } catch (error) {
      if (s === this.current) this.stop(error.code === "EADDRINUSE" ? "本地端口已被占用" : error.message);
    }
  }
  async handle(s, req, res) {
    const reject = (code = 403) => res.writeHead(code, headers).end();
    if (!s.origin || s !== this.current || req.headers.host !== new URL(s.origin).host ||
        req.headers["x-forwarded-proto"] === "http") return reject();
    if (req.method === "GET" && req.url === "/ready") {
      return res.writeHead(200, { ...headers, "Content-Type": "text/plain" }).end(s.marker);
    }
    if (req.method === "GET") {
      const name = req.url === "/" ? "index.html" : req.url.slice(1);
      if (!assets.has(name)) return reject(404);
      const file = await fs.promises.readFile(path.join(__dirname, "public", name));
      return res.writeHead(200, { ...headers, "Content-Type": assets.get(name) }).end(file);
    }
    if (req.method !== "POST" || req.url !== "/control" || req.headers.origin !== s.origin ||
        req.headers["content-type"] !== "application/octet-stream") return reject();
    if (Date.now() - s.since > 10000) { s.since = Date.now(); s.hits = 0; }
    if (++s.hits > 60) return reject(429);
    let size = 0;
    const chunks = [];
    for await (const chunk of req) {
      if ((size += chunk.length) > 36000) return reject(413);
      chunks.push(chunk);
    }
    if (s !== this.current || Date.now() >= s.expires || size < 30) return reject();
    let packet;
    try { packet = unpack(s.key, Buffer.concat(chunks), s.origin); } catch { return reject(); }
    const { body, reply } = packet;
    const send = value => res.writeHead(200, { ...headers, "Content-Type": "application/octet-stream" }).end(reply(value));
    if (s.phase === "scan" && body.action === "pair" && typeof body.key === "string" && /^[\da-f]{64}$/.test(body.key)) {
      s.key = Buffer.from(body.key, "hex");
      s.code = String(crypto.randomInt(100000, 1000000));
      this.phase(s, "pending", 90000);
      return send({ pending: s.code });
    }
    if (s.phase === "pending" && body.action === "state") return send({ pending: s.code });
    if (s.phase !== "online") return reject();
    if (body.action === "leave" && body.challenge === s.challenge) {
      send({ accepted: true });
      this.stop();
      return;
    }
    const reading = body.action === "state";
    const request = reading ? { action: "state", session: s.ids.includes(body.session) ? body.session : s.ids[0] }
      : command(body, s.ids);
    if (!request || (!reading && body.challenge !== s.challenge)) return reject(409);
    if (s.lock || (reading && s.reading)) return reject(409);
    if (!reading) { s.challenge = secret(); s.lock = true; }
    else s.reading = true;
    try {
      const answer = await this.dispatch({ ...request, ids: s.ids }, s.abort.signal);
      if (this.current !== s || Date.now() >= s.expires) return reject();
      if (!reading) return send({ error: answer.error, accepted: !answer.error });
      const hash = crypto.createHash("sha256").update(JSON.stringify(answer)).digest("base64url");
      return send({ challenge: s.challenge, hash, state: hash === body.hash ? undefined : answer });
    } finally {
      if (reading) s.reading = false;
      else s.lock = false;
    }
  }
}
module.exports = { MobileServer };
