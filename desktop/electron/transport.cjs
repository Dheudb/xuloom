const { spawn } = require("node:child_process");
const readline = require("node:readline");
const path = require("node:path");

class EngineTransport {
  constructor({ python, engineRoot, project, onEvent, isolated = false, remote }) {
    this.pending = new Map();
    this.sequence = 0;
    this.closed = false;
    this.stderr = "";
    this.child = spawn(
      python,
      [...(isolated ? ["-I"] : []), "-u", "-m", remote ? "xuloom.remote.proxy" : "xuloom.desktop.bridge",
        ...(remote ? ["--connection", remote.id, "--binding", Buffer.from(JSON.stringify(remote.binding)).toString("base64"),
          ...(remote.machine ? ["--machine", Buffer.from(JSON.stringify(remote.machine)).toString("base64")] : [])] : [])],
      {
        cwd: project,
        windowsHide: true,
        stdio: ["pipe", "pipe", "pipe"],
        env: {
          ...process.env,
          PYTHONPATH: [engineRoot, process.env.PYTHONPATH]
            .filter(Boolean)
            .join(path.delimiter),
          PYTHONIOENCODING: "utf-8",
          PYTHONUNBUFFERED: "1",
        },
      },
    );
    this.lines = readline.createInterface({ input: this.child.stdout });
    this.exited = new Promise((resolve) => {
      this.child.once("exit", resolve);
      this.child.once("error", resolve);
    });
    this.lines.on("line", (line) => {
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        return;
      }
      if (!message || typeof message !== "object" || Array.isArray(message)) return;
      if (message.id == null) {
        if (message.event && typeof message.event.type === "string") onEvent(message.event);
        return;
      }
      const pending = this.pending.get(message.id);
      if (!pending) return;
      clearTimeout(pending.timer);
      this.pending.delete(message.id);
      if (Object.hasOwn(message, "event") || message.error != null || message.errorCode || !Object.hasOwn(message, "result")) {
        const detail = typeof message.error === "string" ? message.error : "";
        const error = new Error(detail || "引擎没有返回有效的确认");
        if (typeof message.errorCode === "string") error.code = message.errorCode;
        pending.reject(error);
      } else {
        pending.resolve(message.result);
      }
    });
    this.child.stderr.on("data", (chunk) => {
      this.stderr = (this.stderr + chunk.toString("utf8")).slice(-6000);
    });
    const fail = (message, details = {}) => {
      if (this.closed) return;
      this.closed = true;
      for (const pending of this.pending.values()) {
        clearTimeout(pending.timer);
        pending.reject(new Error(message));
      }
      this.pending.clear();
      this.lines.close();
      if (!this.closing) onEvent({ type: "engine_exit", message, ...details });
    };
    this.lines.on("error", error => {
      // A reply can never arrive on a failed stdout pipe. Closing input lets
      // the owned engine checkpoint and release its writer on EOF.
      this.child.stdin.end();
      fail("无法读取引擎回执：" + error.message);
    });
    this.child.stderr.on("error", error => {
      this.stderr = (this.stderr + "\n" + error.message).slice(-6000);
    });
    this.child.on("error", (error) =>
      fail("Python 启动失败：" + error.message),
    );
    // An exit can precede the last stdout data. Keep draining the pipe for
    // pending acknowledgements, with a bound if a descendant inherited it.
    let drain;
    const finish = (code, signal) => {
      clearTimeout(drain);
      fail("Python 引擎已退出 (" + code + ")。" + this.stderr, { exitCode: code, signal });
    };
    this.child.once("exit", (code, signal) => {
      this.exiting = true;
      drain = setTimeout(() => finish(code, signal), 3000);
      drain.unref?.();
    });
    this.child.once("close", finish);
    this.child.stdin.on("error", () => {});
  }
  request(method, params = {}) {
    if (this.closed || this.exiting) return Promise.reject(new Error("Engine is closed"));
    return new Promise((resolve, reject) => {
      const id = ++this.sequence;
      const payload = JSON.stringify({ id, method, params }) + "\n";
      const timer = ["attachments.import", "attachments.download", "maintenance.backup", "maintenance.inspect"].includes(method) ? undefined : setTimeout(
        () => {
          this.pending.delete(id);
          reject(new Error("请求超时：" + method));
        },
        method === "context.compact" ? 1200000 : method === "mcp.reload" ? 180000 : 60000,
      );
      this.pending.set(id, { resolve, reject, timer });
      const failed = error => {
        if (!error || !this.pending.delete(id)) return;
        clearTimeout(timer);
        reject(error);
      };
      try {
        this.child.stdin.write(payload, failed);
      } catch (error) {
        failed(error);
      }
    });
  }
  close() {
    return this.closePromise ||= this.dispose().catch((error) => {
      this.closeError = error;
      this.closing = false;
      this.closePromise = undefined;
      throw error;
    });
  }
  async dispose() {
    if (this.closed || this.exiting) return this.exited;
    this.closing = true;
    const reply = await this.request("shutdown");
    if (reply?.closed !== true) throw new Error("引擎未确认关闭，请重试");
    this.closeError = undefined;
    this.child.stdin.end();
    const timeout = setTimeout(() => {
      if (!this.closed) this.child.kill();
    }, 3000);
    await this.exited;
    clearTimeout(timeout);
  }
}
module.exports = { EngineTransport };
