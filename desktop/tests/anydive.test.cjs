const test = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const path = require("node:path");
const { controller } = require("../electron/anydive.cjs");

function fixture(t) {
  const root = path.resolve(__dirname, "..");
  const app = { getAppPath: () => root, getPath: () => "profile", isPackaged: true };
  const child = new EventEmitter();
  child.connected = true;
  child.disconnect = () => { child.connected = false; child.emit("exit", 0); };
  const messages = [];
  child.send = message => messages.push(message);
  const exists = t.mock.method(require("node:fs"), "existsSync", () => true);
  const host = controller(app, (bin, args, options) => {
    assert.equal(bin, process.execPath);
    assert.deepEqual(args, ["--xuloom-anydive"]);
    assert.equal(options.env.OPENAI_API_KEY, undefined);
    assert.equal(options.env.DEEPSEEK_API_KEY, undefined);
    assert.equal(options.env.NODE_OPTIONS, undefined);
    return child;
  });
  t.after(() => { host.close(); exists.mock.restore(); });
  const call = (name, session = "a", draft = "") => host.invoke("anydive." + name, { session, draft });
  return { host, child, call, messages };
}
test("AnyDive accepts drafts only after ready and binds replies to the owner", async t => {
  const { host, child, call, messages } = fixture(t);
  const pending = call("open", "a", "review draft");
  assert.deepEqual(messages, []);
  child.emit("message", { type: "ready" });
  assert.deepEqual(messages, [{ type: "show", draft: "review draft" }]);
  child.emit("message", { type: "opened" });
  await pending;
  child.emit("message", { type: "result", text: "verified" });
  assert.equal(await call("result"), "verified");
  assert.equal((await call("status", "b")).hasResult, false);
  for (const name of ["result", "open", "close"]) await assert.rejects(call(name, "b"));
  host.close("b");
  assert(child.connected);
  await call("close");
  assert.equal(await call("result"), "");
  assert.equal((await call("status")).running, false);
});
test("AnyDive fails a pending handoff if the runtime exits, without replay", async t => {
  const { child, call, messages } = fixture(t);
  await assert.rejects(call("open", "a", "x".repeat(16001)));
  const pending = call("open");
  child.disconnect();
  await assert.rejects(pending);
  assert.deepEqual(messages, []);
});

test("IPC disconnect ends ownership before the operating system emits exit", async t => {
  const {child,call} = fixture(t);
  const pending = call("open");
  pending.catch(() => {});
  child.connected = false;
  child.emit("disconnect");
  assert.equal((await call("status")).running,false);
  await assert.rejects(pending);
});
test("a delayed callback from the last draft cannot reject a later handoff", async t => {
  const {child,call} = fixture(t);
  let fail;
  child.send = (_, callback) => { fail = callback; };
  const first = call("open");
  child.emit("message", {type:"ready"});
  child.emit("message", {type:"opened"});
  await first;
  const late = fail;
  const second = call("open");
  late(Error("late error"));
  child.emit("message", {type:"opened"});
  assert.equal(await second,true);
});
