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
const drafts = new Map(), sideChoices = new Map();
let sideId, mainState;
const focusedId = () => sideId || selected;
let approved = false, synced = false, directory = [], version, reading;
let manuallyVisible = false;
const active = () => manuallyVisible || document.visibilityState !== "hidden";
const deadline = (operation, ms) => {
  let timeout;
  const expired = new Promise((_, reject) => { timeout = setTimeout(() => reject(Error("timeout")), ms); });
  return Promise.race([operation, expired]).finally(() => clearTimeout(timeout));
};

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
async function post(body, credential = key, signal) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const encrypted = await crypto.subtle.encrypt({
    name: "AES-GCM", iv, additionalData: bytes("request " + location.origin),
  }, credential, bytes(JSON.stringify(body)));
  const res = await fetch("/control", {
    method: "POST", headers: { "Content-Type": "application/octet-stream" }, cache: "no-store",
    credentials: "omit", redirect: "error", body: concat(iv, new Uint8Array(encrypted)),
    signal,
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
  if ($("sheet").open) {
    $("error").textContent = text;
    $("error").hidden = !text;
    return;
  }
  $("notice").textContent = text;
  $("notice").hidden = !text;
}
function pairing(heading, hint, digits = "") {
  main.hidden = true;
  closeMenus();
  $("sideToggle").hidden = $("menu").hidden = $("more").hidden = $("compose").hidden = true;
  $("title").textContent = "Xuloom";
  $("group").textContent = "";
  $("pair").hidden = false;
  $("heading").textContent = heading;
  $("digits").textContent = digits;
  $("retry").hidden = !key;
  $("retry").textContent = digits ? "我已确认，立即检查" : "重新连接";
  $("hint").textContent = hint;
}
function forget() {
  clearTimeout(timer);
  generation++;
  key = state = selected = hash = challenge = undefined;
  approved = synced = false;
  directory = []; projects = []; roots = []; collapsed.clear();
  version = undefined;
  drafts.clear(); sideChoices.clear(); mainState = sideId = undefined;
  $("sidePane").hidden = true;
  $("text").value = "";
  for (const id of ["log", "sideLog", "sidePicker", "sessions", "body", "models", "detail", "tool", "activity"]) $(id).replaceChildren();
  notice("");
  network("未连接");
  pairing("请重新扫码", "在电脑左下角打开「手机远控」，用系统相机扫描新二维码。");
  storage(null).catch(() => {});
}
function buttons() {
  const locked = working || !challenge || focusedId() !== state?.id;
  $("sideToggle").disabled = $("sidePicker").disabled = $("sideClose").disabled = working;
  $("sideToggle").classList.toggle("running", !sideId && !!current()?.sides.some(id => running.includes(id)));
  $("sideNew").disabled = locked || !mainState || mainState.loading || mainState.unavailable;
  $("sideSync").disabled = locked || !sideId || !state || state.busy || state.loading || state.unavailable || state.waiting;
  if (!state || state.empty || state.unavailable || state.loading) return;
  for (const id of ["models", "stop", "allow", "deny", "send", "takeover", "effort"]) $(id).disabled = locked;
  $("models").disabled ||= !state.models.length;
  $("effort").disabled = $("models").disabled;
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
let projects = [], roots = [], running = [];
const collapsed = new Set();
function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function row(icon, label, handler, cls = "row") {
  const button = node("button", "", cls);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#i-" + icon);
  svg.append(use);
  button.append(svg);
  if (cls === "icon") button.setAttribute("aria-label", label);
  else button.append(node("span", label));
  button.onclick = handler;
  return button;
}
const current = () => directory.find(s => s.id === selected);
function showDirectory() {
  const item = current();
  $("title").textContent = item ? item.title || "新对话" : "Xuloom";
  $("group").textContent = item ? (item.group || "独立对话") + (sideId && mainState?.busy ? " · 主聊运行中" : "") : "本地工作区";
  const term = $("filter").value.trim().toLowerCase();
  const target = $("sessions");
  const fragment = document.createDocumentFragment();
  const rows = [...directory].sort((a, b) => b.updated - a.updated);
  function add(s) {
    const el = row(s.pinned ? "pin" : "chat", s.title || "新对话", () => switchTo(s.id));
    el.dataset.id = s.id;
    el.classList.toggle("active", selected === s.id);
    if (running.includes(s.id)) el.append(node("small", "运行中", "live"));
    else if (s.updated) el.append(node("small", new Date(s.updated).toLocaleDateString("zh-CN", { month:"numeric", day:"numeric" })));
    fragment.append(el);
  }
  const caption = text => fragment.append(node("div", text, "caption"));
  const groups = new Map();
  for (const s of rows) {
    if (!groups.has(s.projectId)) groups.set(s.projectId, []);
    groups.get(s.projectId).push(s);
  }
  function group(id) { groups.get(id)?.forEach(add); }
  if (term) {
    const results = rows.filter(s => (s.group + " " + s.title).toLowerCase().includes(term));
    caption(results.length ? "搜索结果 · " + results.length : "没有匹配的对话");
    results.forEach(add);
  } else {
    const pinned = rows.filter(s => s.pinned);
    if (pinned.length) { caption("已置顶"); pinned.forEach(add); }
    if (projects.length) caption("项目");
    for (const p of projects) {
      const bar = node("div", "", "project");
      const toggle = row("folder", p.name, () => {
        if (collapsed.has(p.id)) collapsed.delete(p.id);
        else collapsed.add(p.id);
        showDirectory();
      });
      toggle.setAttribute("aria-expanded", String(!collapsed.has(p.id)));
      bar.append(toggle, row("plus", "在 " + p.name + " 新建对话", () => newChat(p.id), "icon"));
      fragment.append(bar);
      if (!collapsed.has(p.id)) group(p.id);
    }
    if (groups.has("")) { caption("独立对话"); group(""); }
  }
  target.replaceChildren(fragment);
}
function closeMenus() {
  for (const id of ["drawer", "sheet"]) if ($(id).open) $(id).close();
}
function sheet(title, ...items) {
  closeMenus();
  $("sheetHeading").textContent = title;
  $("body").replaceChildren(...items);
  $("error").hidden = true;
  $("sheet").showModal();
}
function field(hint, value = "") {
  const input = node("input");
  input.type = "text";
  input.placeholder = hint;
  input.setAttribute("aria-label", hint);
  input.value = value;
  input.maxLength = 100;
  return input;
}
function submit(label, callback) {
  const button = node("button", label, "primary");
  button.onclick = callback;
  return button;
}
function newChat(project) {
  collapsed.delete(project);
  void act("newChat", { project });
}
function chooseChat() {
  sheet("新对话", row("chat", "独立对话", () => newChat("")),
    row("plus", "创建项目", projectForm), ...projects.map(p => row("folder", p.name, () => newChat(p.id))));
}
function projectForm() {
  const select = node("select");
  select.setAttribute("aria-label", "共享目录");
  for (const r of roots) select.add(new Option(r.name + " · " + r.path, r.id));
  const location = node("p");
  const list = node("div");
  list.id = "folders";
  const choice = node("label", "", "choice");
  const create = node("input");
  create.type = "checkbox";
  create.checked = true;
  choice.append(create, "在此处新建同名文件夹");
  const name = field("项目名称");
  let parts = [], serial = 0, suggested = "";
  const confirm = submit("创建项目并开始对话", () => {
    if (!name.value.trim()) return name.focus();
    void act("newProject", { name: name.value.trim(), root: select.value, parts, createFolder: create.checked });
  });
  async function browse(next) {
    const token = ++serial;
    confirm.disabled = true;
    list.replaceChildren(node("p", "正在读取文件夹…"));
    const root = roots.find(r => r.id === select.value);
    if (!root) return;
    location.textContent = [root.path, ...next].join(root.path.includes("\\") ? "\\" : "/");
    let data;
    try { data = await deadline(post({ action: "folders", root: root.id, parts: next }), 10000); }
    catch { data = { error: "连接中断，请重试。" }; }
    if (serial !== token || !list.isConnected) return;
    list.replaceChildren();
    if (next.length) list.append(row("up", "上一级", () => browse(next.slice(0, -1))));
    if (data.error) return list.append(node("p", data.error), row("folder", "重试", () => browse(next)));
    parts = next;
    if (!name.value || name.value === suggested) name.value = suggested = next.at(-1) || "";
    create.checked = !next.length;
    if (!data.folders.length) list.append(node("p", "没有可浏览的子文件夹"));
    for (const folder of data.folders) list.append(row("folder", folder, () => browse([...parts, folder])));
    if (data.capped) list.append(node("p", "仅显示前 2000 个子文件夹"));
    list.scrollTop = 0;
    confirm.disabled = false;
  }
  sheet("创建项目", select, location, list, choice, name, confirm);
  select.onchange = () => browse([]);
  void browse([]);
}
function more() {
  const item = current();
  if (!item || state?.unavailable || state?.loading) return chooseChat();
  const items = [row("compose", "新对话", chooseChat)];
  if (sideId) items.push(row("side", "关闭侧聊", () => selectSide()));
  else items.push(row("pin", item.pinned ? "取消置顶" : "置顶对话", () => act("pin", { pinned: !item.pinned })),
    row("compose", "重命名", () => {
      const name = field("对话名称", item.title);
      sheet("重命名", name, submit("保存", () => name.value.trim() && act("rename", { name: name.value.trim() })));
    }));
  items.push(row("folder", "文件变更 · " + state.changes.length, () => {
      const files = state.changes.map(f => {
        const detail = node("details");
        detail.append(node("summary", f.path + (f.added == null ? "" : "  +" + f.added + " −" + f.removed)),
          node("pre", (f.diff || "无文本差异") + (f.truncated ? "\n… 请在电脑上查看完整变更" : "")));
        return detail;
      });
      sheet("最近文件变更", ...files.length ? files : [node("p", "还没有文件变更")]);
    }));
  sheet(sideId ? "侧聊选项" : item.title || "对话选项", ...items);
}
function switchTo(id) {
  if (working) return;
  closeMenus();
  generation++;
  notice("");
  selected = id;
  sideId = undefined;
  $("sidePane").hidden = $("sideToggle").hidden = true;
  hash = challenge = undefined;
  $("filter").value = "";
  showDirectory();
  switching("正在打开会话…");
  void poll();
}
function selectSide(id) {
  if (working || !mainState || mainState.id !== selected) return;
  closeMenus();
  notice("");
  generation++;
  sideId = id;
  if (id) sideChoices.set(selected, id);
  hash = undefined;
  render({ ...mainState, side: id ? { id, loading: true } : undefined });
  buttons();
  void poll();
}
$("sideToggle").onclick = () => {
  if (sideId) return selectSide();
  const sides = current()?.sides || [];
  const saved = sideChoices.get(selected);
  if (sides.length) selectSide(sides.includes(saved) ? saved : sides.at(-1));
  else void act("newSide");
};
$("sideNew").onclick = () => act("newSide");
$("sidePicker").onchange = () => selectSide($("sidePicker").value);
$("sideClose").onclick = () => selectSide();
$("sideSync").onclick = () => act("syncSide");
$("menu").onclick = () => { $("drawer").showModal(); };
$("compose").onclick = $("new").onclick = $("start").onclick = chooseChat;
$("project").onclick = $("create").onclick = projectForm;
$("more").onclick = more;
$("effort").onchange = () => act("effort", { effort: $("effort").value });
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.querySelector(".close").onclick = closeMenus;
  dialog.onclick = event => {
    const rect = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX > rect.right || event.clientY < rect.top || event.clientX < rect.left)) closeMenus();
  };
}
function switching(message) {
  $(sideId ? "sideLog" : "log").textContent = message;
  $("status").textContent = message;
  $("access").textContent = $("activity").textContent = "";
  $("permission").hidden = $("controls").hidden = $("text").hidden = true;
  $("empty").hidden = true;
  $("log").hidden = false;
  challenge = undefined;
}
function articles(messages) {
  return messages.map(m => node("article", (m.continued ? "… " : "") + m.text, m.role));
}
async function earlier(cursor, session) {
  const list = node("div");
  sheet("更早的消息", list);
  async function load(before) {
    const button = submit("正在读取…", () => load(before));
    button.disabled = true;
    list.prepend(button);
    try {
      const page = await deadline(post({ action: "history", session, before }), 15000);
      if (!page.messages) throw Error("Unavailable");
      if (!list.isConnected || !$("sheet").open) return;
      const container = $("body"), height = container.scrollHeight;
      button.remove();
      list.prepend(...articles(page.messages));
      if (page.before) list.prepend(submit("查看更早的消息", e => { e.currentTarget.remove(); void load(page.before); }));
      container.scrollTop = Math.max(0, container.scrollHeight - Math.max(container.clientHeight, height) - 64);
    } catch {
      button.textContent = "读取失败，点击重试";
      button.disabled = false;
      button.onclick = () => { button.remove(); void load(before); };
    }
  }
  await load(cursor);
}
function renderLog(log, chat, switched, side = false) {
  const follow = switched || log.scrollHeight - log.scrollTop - log.clientHeight < 72;
  const top = log.scrollTop;
  if (chat.messages.length) {
    log.replaceChildren(...articles(chat.messages));
    if (chat.before) log.prepend(submit("查看更早的消息", () => earlier(chat.before, chat.id)));
  } else {
    const welcome = node("div", "", "welcome");
    welcome.append(node("b", side ? "在这里单独提问" : "想做点什么？"),
      node("span", side ? "参考主对话快照，消息只留在侧聊。" : current()?.group || "独立对话"));
    log.replaceChildren(welcome);
  }
  log.scrollTop = follow ? log.scrollHeight : top;
}
function render(next) {
  const mainChanged = next.id !== mainState?.id;
  const followMain = $("log").scrollHeight - $("log").scrollTop - $("log").clientHeight < 72;
  const { side, ...parent } = next;
  mainState = parent;
  selected = parent.id;
  sideId = side?.id;
  if (sideId) sideChoices.set(selected, sideId);
  const focus = side || parent;
  const switched = focus.id !== state?.id;
  state = focus;
  main.hidden = false;
  $("menu").hidden = $("more").hidden = $("compose").hidden = false;
  $("sideToggle").hidden = !!(parent.empty || parent.loading || parent.unavailable);
  $("sideToggle").setAttribute("aria-expanded", String(!!sideId));
  $("sidePane").hidden = !sideId;
  $("pair").hidden = true;
  $("controls").hidden = $("text").hidden = false;
  if (switched) {
    closeMenus();
    $("text").value = drafts.get(focus.id) || "";
    $("text").placeholder = sideId ? "在侧聊中提问…" : "给 Xuloom 发消息…";
    $("text").setAttribute("aria-label", sideId ? "侧聊输入" : "输入消息");
  }
  $("empty").hidden = !parent.empty;
  $("log").hidden = !!parent.empty;
  showDirectory();
  if (parent.empty) {
    $("controls").hidden = $("text").hidden = $("permission").hidden = true;
    for (const id of ["status", "log", "access", "activity"]) $(id).textContent = "";
    return;
  }
  if (!parent.loading && !parent.unavailable) renderLog($("log"), parent, mainChanged || followMain);
  if (sideId) {
    options("sidePicker", (current()?.sides || []).map((id, i) =>
      [id, "侧聊 " + (i + 1) + (running.includes(id) ? " · 运行中" : "")]), sideId);
    const info = side.sideContext;
    $("snapshot").textContent = info ? "主对话快照 · " + new Date(info.syncedAt).toLocaleTimeString("zh-CN",
      { hour: "2-digit", minute: "2-digit" }) + (info.truncated ? " · 节选" : "") : side.loading ? "正在打开侧聊…" : "尚未同步主对话";
  }
  if (state.loading || state.unavailable) {
    switching(state.error || (sideId ? "正在打开侧聊…" : "正在打开会话…"));
    return;
  }
  if (sideId) renderLog($("sideLog"), side, switched, true);
  else if (switched) $("sideLog").replaceChildren();
  const choices = state.models.map(m => [m.value, m.label]);
  if (!choices.some(([value]) => value === state.model)) choices.unshift([state.model, state.modelName]);
  options("models", choices, state.model);
  $("effort").hidden = !state.reasoning;
  if (state.reasoning) {
    const labels = { default:"默认", none:"关闭", minimal:"最低", low:"低", medium:"中", high:"高", xhigh:"极高", max:"最高" };
    options("effort", state.reasoning.options.map(v => [v, labels[v] || v]), state.reasoning.effort);
  }
  $("access").textContent = state.full ? "完全访问" : "按需审批";
  $("access").classList.toggle("full", state.full);
  $("status").textContent = state.waiting ? (state.approval ? "等待确认" : "请在电脑上处理请求") :
    state.hasDraft ? "请先处理电脑草稿或排队消息" : state.stopped ? "已停止" : state.hasError ? "请在电脑上检查错误" :
    state.busy ? (state.queued ? "运行中 · 排队 " + state.queued : "运行中") : "就绪";
  $("activity").textContent = state.activity.map(a => a.name + " · " + (a.statusLabel || a.status)).join("　");
  $("permission").hidden = !state.approval;
  $("tool").textContent = state.approval?.tool || "";
  $("detail").textContent = state.approval?.detail || "";
  $("stop").hidden = !state.canStop;
  $("takeover").hidden = !state.busy || !state.canSend;
  $("send").setAttribute("aria-label", state.busy ? "补充" : "发送");
  if (followMain || mainChanged) $("log").scrollTop = $("log").scrollHeight;
}
function schedule(ms) {
  clearTimeout(timer);
  if (key && active() && !working) timer = setTimeout(poll, ms);
}
async function poll() {
  if (working || !key || !active()) return;
  clearTimeout(timer);
  const number = ++generation;
  reading?.abort();
  const controller = reading = new AbortController();
  try {
    const body = approved ? { action: "state", session: selected, side: sideId, hash, version, synced } : { action: "check" };
    const data = await deadline(post(body, key, controller.signal), approved ? 20000 : 7000);
    if (number !== generation) return;
    if (data.pending) {
      network("等待确认");
      pairing("在电脑上确认连接", "核对两端的六位数字，再在电脑上点击「确认连接」。", data.pending);
      return schedule(1200);
    }
    if (data.approved) {
      approved = true;
      network("已确认", true);
      pairing("电脑已确认", "正在同步聊天列表…");
      return schedule(0);
    }
    if (data.running && data.running.join() !== running.join()) {
      running = data.running;
      if (!data.sessions && state) showDirectory();
    }
    if (data.sessions) {
      directory = data.sessions;
      projects = data.projects || [];
      roots = data.roots || [];
      version = data.version;
      if (state) showDirectory();
    }
    if (data.state?.error && !data.state.unavailable) {
      data.state = { id: selected || directory[0]?.id, error: data.state.error, unavailable: true };
    }
    if (data.state) render(data.state);
    if (!state) throw Error("state");
    offlineSince = undefined;
    hash = data.hash;
    challenge = data.challenge;
    network("已连接", true);
    buttons();
    if (state.loading) return schedule(750);
    if (state.unavailable) return schedule(6000);
    const first = !synced;
    synced = true;
    schedule(first ? 450 : state.busy || mainState?.busy ? 950 : 3200);
  } catch (error) {
    if (number !== generation) return;
    if (error.message === "403") return forget();
    offlineSince ||= Date.now();
    const interrupted = Date.now() - offlineSince > 30000;
    if (!state || interrupted) {
      pairing(approved ? "电脑已确认，正在重试同步" : "正在重新检查配对", "请保持电脑联网。若远控已关闭，请重新扫码。");
      hash = undefined;
    }
    network("正在重连");
    challenge = undefined;
    if (state && !state.unavailable && !state.loading) buttons();
    schedule(approved ? 3000 : 1500);
  } finally {
    controller.abort();
    if (reading === controller) reading = undefined;
  }
}
async function act(action, params = {}) {
  const independent = ["newChat", "newProject", "leave"].includes(action);
  if (working || !state || (!independent && (state.loading || state.unavailable || state.id !== focusedId()))) return;
  if (!challenge) return notice("正在重新连接，请稍后再试。");
  working = true;
  generation++;
  clearTimeout(timer);
  notice("");
  if (action === "newSide") notice("正在新建侧聊…");
  const actionController = new AbortController();
  const ownerAction = ["newSide", "pin", "rename"].includes(action);
  const target = ownerAction ? mainState : state;
  const request = { action, challenge, session: target.id, revision: target.revision, ...params };
  challenge = undefined;
  buttons();
  try {
    const reply = await deadline(post(request, key, actionController.signal), 25000);
    if (reply.error) notice(reply.error);
    else if (action === "newSide") notice("");
    if (reply.accepted && action === "syncSide") notice("已同步主对话。");
    if (reply.accepted) closeMenus();
    if (reply.created && action === "newSide") {
      sideId = reply.created;
      version = undefined;
      switching("正在打开侧聊…");
    } else if (reply.created) {
      sideId = undefined;
      $("sidePane").hidden = $("sideToggle").hidden = true;
      selected = reply.created;
      version = undefined;
      $("filter").value = "";
      switching("正在打开会话…");
    }
    if (reply.accepted && params.text && $("text").value === params.text) {
      $("text").value = "";
      drafts.delete(target.id);
    }
  } catch (error) {
    notice(error.message === "409" ? "会话有更新，请核对后重试。" : "未收到确认，请先检查对话，避免重复发送。");
  } finally {
    actionController.abort();
    working = false;
    hash = undefined;
    if (action === "leave") forget();
    else void poll();
  }
}
$("filter").oninput = showDirectory;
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
  manuallyVisible = false;
  if (!active()) {
    clearTimeout(timer);
    challenge = undefined;
    if (!state?.loading && !state?.unavailable) buttons();
  }
  else void poll();
});
for (const event of ["pageshow", "online", "focus"]) {
  window.addEventListener(event, () => { if (!reading) void poll(); });
}
async function connect() {
  $("retry").hidden = true;
  if (!window.isSecureContext || !crypto.subtle) {
    return pairing("需要安全连接", "请使用系统浏览器打开 HTTPS 地址。");
  }
  try {
    if (/^[\w-]{43}$/.test(fragment)) {
      const raw = crypto.getRandomValues(new Uint8Array(32));
      const qr = await keyFrom(Uint8Array.from(atob(fragment.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0)));
      const result = await deadline(post({ action: "pair", key: [...raw].map(x => x.toString(16).padStart(2, "0")).join("") }, qr), 25000);
      key = await keyFrom(raw);
      pairing("在电脑上确认连接", "请核对电脑上显示的数字。", result.pending);
      // Embedded browsers can leave IndexedDB.open pending indefinitely.
      // The in-memory key is enough to finish this pairing.
      void storage(key).catch(() => {});
    } else key = await deadline(storage(), 4000);
    if (!key) return forget();
    void poll();
  } catch (error) {
    if (error.message === "403") return forget();
    pairing("连接失败", "检查电脑网络和二维码有效期后再试。");
    $("retry").hidden = false;
  }
}
$("retry").onclick = () => {
  if (!key) return void connect();
  manuallyVisible = true;
  network("正在检查");
  void poll();
};
void connect();
