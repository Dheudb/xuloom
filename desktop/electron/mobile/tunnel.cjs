const path = require("node:path");
const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");

// Pin localhost.run's published Ed25519 host key. Never use the user's SSH keys,
// agent, config, known_hosts or forwards. The app owns only this child.
function openTunnel(port, signal, closed) {
  const ssh = process.platform === "win32"
    ? path.join(process.env.SystemRoot, "System32", "OpenSSH", "ssh.exe") : "/usr/bin/ssh";
  const flags = ["StrictHostKeyChecking=yes", "UserKnownHostsFile=known_hosts", "GlobalKnownHostsFile=none",
    "IdentityFile=none", "IdentityAgent=none", "BatchMode=yes", "ForwardAgent=no", "ExitOnForwardFailure=yes",
    "ConnectTimeout=15", "ServerAliveInterval=25", "ServerAliveCountMax=3"];
  const child = spawn(ssh, ["-F", "none", "-T", ...flags.flatMap(value => ["-o", value]),
    "-R", "80:127.0.0.1:" + port, "nokey@localhost.run", "--", "--output", "json"],
    { cwd: __dirname, stdio: ["pipe", "pipe", "ignore"], windowsHide: true });
  return new Promise((resolve, reject) => {
    let origin;
    const timer = setTimeout(() => fail("连接超时，请检查出站 SSH 或使用固定域名。"), 35000);
    function fail(reason) {
      clearTimeout(timer);
      if (origin && !signal.aborted) closed(reason);
      reject(new Error(reason));
      if (!child.killed) child.kill();
    }
    signal.addEventListener("abort", () => fail("已关闭"), { once: true });
    child.once("error", () => fail("无法启动系统 OpenSSH 客户端。"));
    child.once("exit", () => fail("外网连接已断开，请重新开启并扫码。"));
    const lines = createInterface({ input: child.stdout });
    lines.on("line", line => {
      let event;
      try { event = JSON.parse(line); } catch { return; }
      if (event?.type !== "run.localhost.tunnel.registered" || signal.aborted) return;
      const host = event.subject;
      if (typeof host !== "string" || !/^[a-z0-9-]+\.(?:app\.)?lhr\.life$/.test(host) ||
          event.data?.address !== host || (origin && origin !== "https://" + host))
        return fail("临时域名已变更，请重新开启并扫码。");
      clearTimeout(timer);
      origin = "https://" + host;
      resolve(origin);
    });
  });
}

module.exports = { openTunnel };
