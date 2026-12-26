const { spawn } = require("node:child_process");
const path = require("node:path");
const fs = require("node:fs");

// Only the local main-frame IPC handler owns this channel. No remote, model
// or plugin RPC can trigger desktop control, read a result or start a process.
function controller(app, launch = spawn) {
  let current;
  function close(session) {
    if (!current || (session && session !== current.owner)) return;
    current.closing = true;
    current.pending?.(Error("AnyDive 已退出，请重新打开"));
    if (current.child.connected) current.child.disconnect();
  }

  function start(owner) {
    const root = app.getAppPath();
    if (!fs.existsSync(path.join(root, "vendor/anydive/node_modules/koffi/package.json")))
      throw Error("AnyDive 组件不完整，请重新安装完整版");
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
      /^(SystemRoot|windir|SystemDrive|ComSpec|Path|PATHEXT|ProgramFiles.*|CommonProgramFiles.*|TEMP|TMP|USERPROFILE|HOMEDRIVE|HOMEPATH|APPDATA|LOCALAPPDATA|USERNAME|USERDOMAIN|PROCESSOR_ARCHITECTURE|NUMBER_OF_PROCESSORS|XULOOM_TEST_HEADLESS)$/i.test(key)));
    env.XULOOM_USER_DATA = app.getPath("userData");
    const child = launch(process.execPath, [...(app.isPackaged ? [] : [root]), "--xuloom-anydive"], {
      cwd: root, env, windowsHide: true, stdio: ["ignore", "ignore", "ignore", "ipc"],
    });
    const state = current = { owner, child, result: "", pending: null, closing: false };
    const exit = () => {
      if (current === state) current = undefined;
      state.pending?.(Error("AnyDive 已退出，请重新打开"));
    };
    child.once("error", exit);
    child.once("exit", exit);
    child.once("disconnect", exit);
    child.on("message", message => {
      if (current !== state || !message || state.closing) return;
      if (message.type === "result" && typeof message.text === "string") state.result = message.text.slice(0, 32000);
      if (message.type === "ready") state.ready = true;
      if (message.type === "opened") state.pending?.(message.error ? Error(message.error) : null);
      if (message.type === "ready") state.send?.();
    });
    return state;
  }
  async function invoke(method, { session, draft = "" }) {
    if (method === "anydive.status") return {
      running: !!current, owned: current?.owner === session, hasResult: current?.owner === session && !!current.result,
    };
    if (current && current.owner !== session) throw Error("请先在原会话退出 AnyDive");
    if (method === "anydive.close") { close(session); return; }
    if (method === "anydive.result") return current?.result || "";
    if (method !== "anydive.open" || typeof draft !== "string" || draft.length > 16000)
      throw Error("AnyDive 仅接受不超过 16000 字符的文本草稿");
    const state = current || start(session);
    if (state.pending || state.closing) throw Error("AnyDive 正在启动或退出");
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        state.pending?.(Error("AnyDive 启动超时，请重试"));
        close(session);
      }, 20000);
      const complete = error => {
        if (state.pending !== complete) return;
        clearTimeout(timer);
        state.pending = state.send = undefined;
        if (error) reject(error);
        else resolve(true);
      };
      state.pending = complete;
      state.send = () => {
        state.send = undefined;
        if (!state.child.connected) return complete(Error("AnyDive 连接已断开"));
        try {
          state.child.send({ type: "show", draft }, error => { if (error) complete(error); });
        } catch (error) { complete(error); }
      };
      if (state.ready) state.send();
    });
  }
  return { invoke, close };
}

module.exports = { controller };
