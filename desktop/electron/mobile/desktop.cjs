const { randomUUID } = require("node:crypto");
const { MobileServer } = require("./server.cjs");

function createMobile({ send, sessions, catalogRow, copy }) {
  let owners = [];
  const pending = new Map();
  const owned = () => owners.every(({ id, source, permission }) => {
    try { return sessions.get(id) === source && catalogRow(id).permissionMode === permission; }
    catch { return false; }
  });
  const server = new MobileServer({
    changed: status => {
      if (status.phase === "off") owners = [];
      send({ type: "status", status });
    },
    dispatch(request, signal) {
      if (!owned()) {
        server.stop("已授权的会话或权限发生变化，请重新配对。");
        throw Error("Session changed");
      }
      return new Promise((resolve, reject) => {
        const id = randomUUID();
        const expire = () => finish(null);
        const timer = setTimeout(expire, 15000);
        function finish(value) {
          clearTimeout(timer);
          signal.removeEventListener("abort", expire);
          pending.delete(id);
          if (!value) reject(Error("Desktop unavailable"));
          else resolve(value);
        }
        signal.addEventListener("abort", expire, { once: true });
        pending.set(id, { request, finish });
        send({ type: "request", id, request });
      });
    },
  });
  return {
    stop: () => server.stop(),
    invoke(method, params) {
      switch (method) {
        case "mobile.status": break;
        case "mobile.start": {
          if (server.current || !Array.isArray(params.ids) || !params.ids.length || params.ids.length > 8)
            throw Error("Invalid session selection");
          owners = params.ids.map(id => {
            const source = sessions.get(id);
            if (!source || source.remote) throw Error("Session unavailable");
            return { id, source, permission: catalogRow(id).permissionMode };
          });
          return server.start(params.ids, params.origin, params.funnel === true).then(() => server.status());
        }
        case "mobile.copy": {
          const { url, setup } = server.status();
          if (!url && !setup) throw Error("No active link");
          copy(url || setup);
          break;
        }
        case "mobile.approve":
          if (!owned()) server.stop();
          server.approve(params.code);
          break;
        case "mobile.stop": server.stop(); break;
        case "mobile.reply": return pending.get(params.id)?.finish(params.value);
        // Recheck the grant at the moment the renderer commits a mutation.
        case "mobile.commit": {
          const entry = pending.get(params.id);
          if (!entry || entry.committed || entry.request.action === "state" || !owned()) return false;
          entry.committed = true;
          return true;
        }
        default: throw Error("Unknown mobile operation");
      }
      return server.status();
    },
  };
}
module.exports = { createMobile };
