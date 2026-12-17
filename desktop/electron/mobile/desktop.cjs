const { randomUUID } = require("node:crypto");
const { key, locations, browse } = require("./workspace.cjs");
const { MobileServer } = require("./server.cjs");

function localRows(snapshot) {
  const result = new Map();
  const add = (rows, group, projectId = "") => {
    for (const row of rows || []) {
      if (row.archived || row.error || row.remote) continue;
      result.set(row.id, { id: row.id, project: row.project, sessionId: row.sessionId,
        permission: row.permissionMode, group, projectId, created: row.created, updated: row.updated, pinned: !!row.pinned, title: (row.title || "").slice(0, 80), sideParent: row.sideParent });
    }
  };
  add(snapshot.standalone, "");
  for (const project of snapshot.projects) {
    if (!project.remote && !project.archived && !project.error) add(project.sessions, project.name, project.path && key(project.path));
  }
  return result;
}

// Side chats belong to a main conversation's panel. Only main conversations
// participate in navigation, even when a side was pinned or updated last.
function mobileConversations(owners) {
  const parents = new Map();
  for (const row of owners.values()) {
    if (row.sideParent) continue;
    const { id, title, group, projectId, pinned, updated } = row;
    parents.set(JSON.stringify([row.project, row.sessionId]), { id, title, group, projectId, pinned, updated, sides: [] });
  }
  const sides = [...owners.values()].filter(row => row.sideParent)
    .sort((a, b) => a.created - b.created || a.id.localeCompare(b.id));
  for (const row of sides) {
    const parent = parents.get(JSON.stringify([row.project, row.sideParent]));
    if (parent) parent.sides.push(row.id);
  }
  return [...parents.values()];
}

function createMobile({ send, sessions, snapshot, load, copy, workspace, defaultDirectory, activeId }) {
  const owners = new Map(), pending = new Map(), revoked = new Set();
  let version = 0, opening, directory, defaults, places;
  function updateDirectory(value) {
    places = { ...locations(value, defaults), directory: defaults.directory };
    const items = mobileConversations(owners);
    directory = { version: ++version, projects: [...places.projects.values()], roots: [...places.roots.values()], items };
  }
  function refresh(value) {
    const current = server.current;
    if (!current) return;
    const rows = localRows(value);
    // A workspace grant includes new chats, but a permission change requires fresh consent.
    for (const [id, grant] of owners) {
      const next = rows.get(id);
      if (next && (next.permission !== grant.permission || next.sessionId !== grant.sessionId)) revoked.add(id);
      if (!next || revoked.has(id)) owners.delete(id);
    }
    for (const [id, row] of rows) if (!revoked.has(id)) owners.set(id, row);
    updateDirectory(value);
    const ids = [...owners.keys()];
    if (current.ids.length !== ids.length || ids.some((id, i) => current.ids[i] !== id)) {
      current.ids = ids;
      server.changed(server.status());
    }
  }
  const server = new MobileServer({
    directory: () => ({ ...directory, running: [...sessions].filter(([id, source]) =>
      owners.has(id) && source.busy).map(([id]) => id) }),
    changed: status => {
      if (status.phase === "off") { owners.clear(); revoked.clear(); opening = directory = defaults = places = undefined; }
      send({ type: "status", status });
    },
    async dispatch(request, signal) {
      const id = request.session;
      if (request.action === "folders") {
        try { return await browse(places.roots, request); }
        catch { return { error: "无法打开该目录，请重新选择文件夹。" }; }
      }
      const grant = owners.get(id);
      if (grant?.sideParent) {
        const parent = directory.items.find(item => item.sides.includes(id));
        if (!parent || ["newSide", "pin", "rename"].includes(request.action))
          return { id, unavailable: true, error: "请从主对话打开侧聊。" };
        request.parent = parent.id;
      } else if (request.action === "syncSide") return { error: "请先打开侧聊。" };
      if (["newChat", "newProject", "newSide", "pin", "rename"].includes(request.action)) {
        const valid = () => !signal.aborted && (!id || (grant && owners.get(id)?.permission === grant.permission));
        try {
          return await workspace(request, valid, defaults);
        } catch {
          return { error: "未能完成操作，请核对电脑上的项目和会话状态。" };
        }
      }
      const unavailable = { id, unavailable: true, error: "该会话暂时无法打开，请切换其他会话或在电脑上检查。" };
      if (!grant) return unavailable;
      let source = sessions.get(id);
      if (opening || !source || source.transport.closed) {
        if (request.action !== "state") return unavailable;
        if (opening) return { id, loading: true };
        const task = opening = load(grant, () => !signal.aborted && owners.get(id)?.permission === grant.permission);
        try { await task; } catch { return unavailable; }
        finally { if (opening === task) opening = undefined; }
        source = sessions.get(id);
      }
      if (signal.aborted || !owners.has(id) || !source || source.remote || source.resumeId !== grant.sessionId ||
          source.permissionMode !== grant.permission) return unavailable;
      request.permission = grant.permission;
      return new Promise((resolve, reject) => {
        const id = randomUUID();
        const expire = () => finish(null);
        const timer = setTimeout(expire, 15000);
        function finish(value) {
          clearTimeout(timer);
          signal.removeEventListener("abort", expire);
          pending.delete(id);
          if (!value || !owners.has(request.session) || sessions.get(request.session) !== source)
            reject(Error("Desktop unavailable"));
          else resolve(value);
        }
        signal.addEventListener("abort", expire, { once: true });
        pending.set(id, { request, source, finish });
        send({ type: "request", id, request });
      });
    },
  });
  return {
    refresh, stop: () => server.stop(),
    invoke(method, params) {
      switch (method) {
        case "mobile.status": break;
        case "mobile.start": {
          if (server.current) throw Error("Already connected");
          const value = snapshot();
          defaults = { directory: defaultDirectory?.(), extra: Array.isArray(params.extra) ? params.extra : [] };
          const active = activeId?.();
          owners.clear();
          revoked.clear();
          for (const [id, row] of [...localRows(value)].sort(([a, x], [b, y]) =>
            Number(b === active) - Number(a === active) || y.updated - x.updated)) owners.set(id, row);
          updateDirectory(value);
          const ids = [...owners.keys()];
          return server.start(ids, params.origin, params.funnel === true).then(() => server.status());
        }
        case "mobile.copy": {
          const { url, setup } = server.status();
          if (!url && !setup) throw Error("No active link");
          copy(url || setup);
          break;
        }
        case "mobile.approve":
          server.approve(params.code);
          break;
        case "mobile.stop": server.stop(); break;
        case "mobile.reply": return pending.get(params.id)?.finish(params.value);
        // Recheck the grant at the moment the renderer commits a mutation.
        case "mobile.commit": {
          const entry = pending.get(params.id);
          if (!entry || entry.committed || entry.request.action === "state" ||
              (entry.request.parent && !directory?.items.some(item => item.id === entry.request.parent && item.sides.includes(entry.request.session))) ||
              owners.get(entry.request.session)?.permission !== entry.request.permission ||
              sessions.get(entry.request.session) !== entry.source || entry.source.permissionMode !== entry.request.permission) return false;
          entry.committed = true;
          return true;
        }
        default: throw Error("Unknown mobile operation");
      }
      return server.status();
    },
  };
}
module.exports = { createMobile, localRows, mobileConversations };
