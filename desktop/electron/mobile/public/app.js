"use strict";
const $ = id => document.getElementById(id);
const main = document.querySelector("main");
const encoder = new TextEncoder();
const bytes = s => encoder.encode(s);
const concat = (...arrays) => new Uint8Array(arrays.flatMap(a => [...a]));
const keyFrom = raw => crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
const fragment = location.hash.slice(1);
history.replaceState(null, "", "/");
let key, state, hash, challenge, selected, timer, generation = 0, working = false, offlineSince;
const drafts = new Map();

// Only the non-exportable device key survives a reload. No transcripts, drafts,
// command retries or QR secrets are persisted.
async function storage(value) {
  const db = await new Promise((resolve, reject) => {
    const open = indexedDB.open("xuloom-phone", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("keys");
    open.onsuccess = () => resolve(open.result);
    open.onerror = reject;
  });
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction("keys", "readwrite");
      const store = tx.objectStore("keys");
      const op = value === undefined ? store.get("current") : value === null ? store.delete("current")
        : store.put({ key: value, until: Date.now() + 8 * 3600000 }, "current");
      tx.oncomplete = () => resolve(op.result?.until > Date.now() ? op.result.key : undefined);
      tx.onabort = reject;
    });
  } finally { db.close(); }
}
async function post(body, credential = key) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const encrypted = await crypto.subtle.encrypt({
    name: "AES-GCM", iv, additionalData: bytes("request " + location.origin),
  }, credential, bytes(JSON.stringify(body)));
  const res = await fetch("/control", {
    method: "POST", headers: { "Content-Type": "application/octet-stream" }, cache: "no-store",
    credentials: "omit", redirect: "error", body: concat(iv, new Uint8Array(encrypted)),
    signal: AbortSignal.timeout(25000),
  });
  if (!res.ok) throw Error(String(res.status));
  const reply = new Uint8Array(await res.arrayBuffer());
  const plain = await crypto.subtle.decrypt({
    name: "AES-GCM", iv: reply.slice(0, 12), additionalData: concat(bytes("reply " + location.origin), iv),
  }, credential, reply.slice(12));
  return JSON.parse(new TextDecoder().decode(plain));
}
function network(label, live = false) {
  $("network").textContent = label;
  $("network").classList.toggle("live", live);
}
function notice(text) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
}
function pairing(heading, hint, digits = "") {
  main.hidden = true;
  $("leave").hidden = true;
  $("pair").hidden = false;
  $("heading").textContent = heading;
  $("digits").textContent = digits;
  $("hint").textContent = hint;
}
function forget() {
  clearTimeout(timer);
  generation++;
  key = state = selected = hash = challenge = undefined;
  drafts.clear();
  $("text").value = "";
  for (const id of ["log", "sessions", "models", "detail", "tool", "activity"]) $(id).replaceChildren();
  notice("");
  network("未连接");
  pairing("请重新扫码", "在电脑左下角打开「手机远控」，用系统相机扫描新二维码。");
  storage(null).catch(() => {});
}
function buttons() {
  if (!state) return;
  const locked = working || !challenge || selected !== state.id;
  for (const id of ["models", "stop", "allow", "deny", "send", "takeover", "sessions"]) $(id).disabled = locked;
  $("models").disabled ||= !state.models.length;
  $("send").disabled ||= !state.canSend || !$("text").value.trim();
  $("takeover").disabled = $("send").disabled;
}
function options(id, entries, selected) {
  const select = $(id);
  if (select.options.length !== entries.length ||
      entries.some(([v, label], i) => select.options[i].value !== v || select.options[i].text !== label)) {
    select.replaceChildren(...entries.map(([value, label]) => new Option(label, value)));
  }
  select.value = selected;
}
function render(next) {
  const switched = next.id !== state?.id;
  state = next;
  selected = state.id;
  main.hidden = false;
  $("leave").hidden = false;
  $("pair").hidden = true;
  if (switched) $("text").value = drafts.get(selected) || "";
  options("sessions", state.sessions.map((s, i) => [s.id, (i + 1) + ". " + (s.side && !s.title.startsWith("侧聊") ? "侧聊 · " : "") + s.title + (s.busy ? " · 运行中" : "")]), selected);
  const choices = state.models.map(m => [m.value, m.label]);
  if (!choices.some(([value]) => value === state.model)) choices.unshift([state.model, state.modelName]);
  options("models", choices, state.model);
  $("access").textContent = state.full ? "完全访问" : "按需审批";
  $("access").classList.toggle("full", state.full);
  $("status").textContent = state.waiting ? (state.approval ? "等待确认" : "请在电脑上处理请求") :
    state.hasDraft ? "请先处理电脑草稿或排队消息" : state.stopped ? "已停止" : state.hasError ? "请在电脑上检查错误" :
    state.busy ? (state.queued ? "运行中 · 排队 " + state.queued : "运行中") : "就绪";
  $("activity").textContent = state.activity.map(a => a.name + " · " + a.status).join("　");
  const log = $("log");
  const follow = switched || log.scrollHeight - log.scrollTop - log.clientHeight < 72;
  const articles = state.messages.map(m => {
    const item = document.createElement("article");
    item.className = m.role;
    item.textContent = m.text;
    return item;
  });
  if (articles.length) log.replaceChildren(...articles);
  else log.textContent = "发送第一条消息，电脑将在此会话中执行任务。";
  $("permission").hidden = !state.approval;
  $("tool").textContent = state.approval?.tool || "";
  $("detail").textContent = state.approval?.detail || "";
  $("stop").hidden = !state.canStop;
  $("takeover").hidden = !state.busy || !state.canSend;
  $("send").textContent = state.busy ? "补充" : "发送";
  if (follow) log.scrollTop = log.scrollHeight;
}
function schedule(ms) {
  clearTimeout(timer);
  if (key && !document.hidden && !working) timer = setTimeout(poll, ms);
}
async function poll() {
  if (working || !key || document.hidden) return;
  const number = ++generation;
  try {
    const data = await post({ action: "state", session: selected, hash });
    if (number !== generation) return;
    offlineSince = undefined;
    if (data.pending) {
      network("等待确认");
      pairing("在电脑上确认连接", "核对两端的六位数字，再在电脑上点击「确认连接」。", data.pending);
      return schedule(1200);
    }
    if (data.state?.error) throw Error("state");
    if (data.state) render(data.state);
    hash = data.hash;
    challenge = data.challenge;
    network("已连接", true);
    buttons();
    schedule(state?.busy ? 950 : 3200);
  } catch (error) {
    if (number !== generation) return;
    if (error.message === "403") return forget();
    offlineSince ||= Date.now();
    if (Date.now() - offlineSince > 30000) {
      pairing("连接已中断", "请检查电脑上的远控状态。临时地址失效后请重新扫码。");
      hash = undefined;
    }
    network("正在重连");
    challenge = undefined;
    buttons();
    if (!state && Date.now() - offlineSince <= 30000) pairing("等待电脑响应", "请检查网络和电脑上的远控状态。临时地址失效后请重新扫码。");
    schedule(3500);
  }
}
async function act(action, params = {}) {
  if (working || !challenge || state.id !== selected) return;
  working = true;
  generation++;
  clearTimeout(timer);
  notice("");
  const request = { action, challenge, session: selected, revision: state.revision, ...params };
  challenge = undefined;
  buttons();
  try {
    const reply = await post(request);
    if (reply.error) notice(reply.error);
    if (reply.accepted && params.text && $("text").value === params.text) {
      $("text").value = "";
      drafts.delete(selected);
    }
  } catch (error) {
    notice(error.message === "409" ? "会话有更新，请核对后重试。" : "未收到确认，请先检查对话，避免重复发送。");
  } finally {
    working = false;
    hash = undefined;
    if (action === "leave") forget();
    else void poll();
  }
}
$("sessions").onchange = () => {
  generation++;
  notice("");
  selected = $("sessions").value;
  hash = challenge = undefined;
  buttons();
  void poll();
};
$("models").onchange = () => act("model", { model: $("models").value });
$("text").oninput = () => { drafts.set(state.id, $("text").value); buttons(); };
$("send").onclick = () => act(state.busy ? "append" : "send", { text: $("text").value });
$("takeover").onclick = () => act("takeover", { text: $("text").value });
$("stop").onclick = () => act("stop");
for (const answer of ["allow", "deny"]) $(answer).onclick = () => {
  if (answer === "deny" || confirm("确认允许电脑执行上面显示的操作？"))
    void act("respond", { answer, requestId: state.approval.id });
};
$("leave").onclick = () => {
  if (working || !confirm("断开手机连接？电脑上已开始的任务将继续。")) return;
  if (challenge) void act("leave");
  else forget();
};
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(timer);
    challenge = undefined;
    buttons();
  }
  else void poll();
});
async function connect() {
  $("retry").hidden = true;
  if (!window.isSecureContext || !crypto.subtle) {
    return pairing("需要安全连接", "请使用系统浏览器打开 HTTPS 地址。");
  }
  try {
    if (/^[\w-]{43}$/.test(fragment)) {
      const raw = crypto.getRandomValues(new Uint8Array(32));
      const qr = await keyFrom(Uint8Array.from(atob(fragment.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0)));
      const result = await post({ action: "pair", key: [...raw].map(x => x.toString(16).padStart(2, "0")).join("") }, qr);
      key = await keyFrom(raw);
      pairing("在电脑上确认连接", "请核对电脑上显示的数字。", result.pending);
      await storage(key).catch(() => {});
    } else key = await storage();
    if (!key) return forget();
    void poll();
  } catch (error) {
    if (error.message === "403") return forget();
    pairing("连接失败", "检查电脑网络和二维码有效期后再试。");
    $("retry").hidden = false;
  }
}
$("retry").onclick = connect;
void connect();
