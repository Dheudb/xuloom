const { execFile, spawn } = require("node:child_process");
const { promisify } = require("node:util");
const { createInterface } = require("node:readline");
const { setTimeout: pause } = require("node:timers/promises");
const https = require("node:https");
const path = require("node:path");

// Do not trust a URL announcement alone. Request a random per-listener marker
// through HTTPS without transmitting the pairing fragment or following redirects.
function probe(origin, marker, signal) {
  return new Promise(resolve => {
    const request = https.get(origin + "/ready", { signal, agent: false }, res => {
      let value = "";
      res.setEncoding("utf8");
      res.on("data", chunk => {
        value += chunk;
        if (value.length > 128) request.destroy();
      });
      res.on("error", () => resolve(false));
      res.on("end", () => resolve(res.statusCode === 200 && value === marker));
      res.on("close", () => resolve(false));
    });
    const timer = setTimeout(() => request.destroy(), 8000);
    request.on("error", () => resolve(false));
    request.on("close", () => { clearTimeout(timer); resolve(false); });
  });
}

async function verify(origin, marker, signal) {
  for (const delay of [0, 1200, 3000]) {
    await pause(delay, undefined, { signal });
    if (await probe(origin, marker, signal)) return;
  }
  throw Error("电脑未能通过 HTTPS 访问本次通道。请检查网络，或切换连接方式后重试。");
}

function funnelOrigin(status, config) {
  if (status.BackendState !== "Running" || !status.Self?.Online)
    throw Error("请先在电脑上登录并连接 Tailscale，然后重试。");
  const host = status.Self.DNSName?.toLowerCase().replace(/\.$/, "");
  if (!host || !/^(?:[a-z0-9-]+\.)+ts\.net$/.test(host))
    throw Error("请先在 Tailscale 管理后台开启 MagicDNS 和 HTTPS。");
  // Never convert an existing private Serve route into a public Funnel.
  if (!config || Object.values(config).some(value => value && (typeof value !== "object" || Object.keys(value).length)))
    throw Error("检测到已有 Tailscale 转发配置，未修改。请改用自己的 HTTPS 域名。");
  return "https://" + host;
}

async function openFunnel(port, signal, closed, setup) {
  const cli = process.platform === "win32"
    ? path.join(process.env.ProgramFiles, "Tailscale", "tailscale.exe") : "/usr/bin/tailscale";
  const read = async args => {
    try {
      const { stdout } = await promisify(execFile)(cli, [...args, "--json"],
        { windowsHide: true, signal, timeout: 8000, maxBuffer: 4 * 1024 * 1024 });
      return JSON.parse(stdout);
    } catch { throw Error("无法读取 Tailscale 状态，请安装并启动电脑端 Tailscale。"); }
  };
  const origin = funnelOrigin(await read(["status"]), await read(["serve", "status"]));
  signal.throwIfAborted();
  // Foreground only. Closing this process drops only its own forwarding session.
  const child = spawn(cli, ["funnel", "--https=443", "http://127.0.0.1:" + port],
    { windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
  return new Promise((resolve, reject) => {
    let ready = false;
    function done() {
      if (signal.aborted) return reject(Error("已关闭"));
      if (ready) closed("Tailscale 公网转发已断开，请重新连接。");
      else reject(Error("请检查 Tailscale 的 HTTPS、Funnel 授权和端口占用。"));
    }
    child.once("error", done);
    child.once("exit", done);
    signal.addEventListener("abort", () => { if (!child.killed) child.kill(); }, { once: true });
    for (const stream of [child.stdout, child.stderr]) {
      createInterface({ input: stream }).on("line", line => {
        if (signal.aborted || ready) return;
        const link = line.match(/https:\/\/login\.tailscale\.com\/[^\s]+/)?.[0];
        if (link) setup(link);
        if (line.includes(origin + "/") || line.trim() === origin) {
          ready = true;
          resolve(origin);
        }
      });
    }
  });
}
module.exports = { verify, openFunnel, funnelOrigin };
