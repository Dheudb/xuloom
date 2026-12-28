const test = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { PassThrough } = require("node:stream");
const processes = require("node:child_process");

function fixture(t) {
  const child = Object.assign(new EventEmitter(), {
    stdin: new PassThrough(), stdout: new PassThrough(), stderr: new PassThrough(),
  });
  t.mock.method(processes, "spawn", () => child);
  const path = require.resolve("../electron/transport.cjs");
  delete require.cache[path];
  const { EngineTransport } = require(path);
  delete require.cache[path];
  const events = [];
  const transport = new EngineTransport({ onEvent: event => events.push(event) });
  t.after(() => { child.stdout.end(); child.emit("exit", 0); child.emit("close", 0); });
  return { transport, child, events };
}

test("a serialization failure doesn't retain pending requests, even without a timer", async t => {
  const { transport } = fixture(t);
  const cycle = {};
  cycle.value = cycle;
  for (const params of [cycle, { number: 1n }]) {
    await assert.rejects(transport.request("maintenance.inspect", params));
    assert.equal(transport.pending.size, 0);
  }
});

test("a failed pipe write rejects even an untimed operation and clears its request", async t => {
  const { transport, child } = fixture(t);
  child.stdin.write = (_, done) => { queueMicrotask(() => done?.(new Error("closed pipe"))); };
  const task = transport.request("attachments.import");
  const outcome = await Promise.race([task.then(() => "resolved", () => "rejected"),
    new Promise(resolve => setImmediate(() => resolve("pending")))]);
  assert.equal(outcome, "rejected");
  assert.equal(transport.pending.size, 0);
});

test("empty error text still means a failed request", async t => {
  const { transport, child } = fixture(t);
  const task = transport.request("stop");
  child.stdout.write('{"id":1,"error":"","errorCode":"session_busy"}\n');
  await assert.rejects(task, e => Boolean(e.message) && e.code === "session_busy");
});

test("final confirmation can arrive between process exit and pipe close", async t => {
  const { transport, child } = fixture(t);
  const task = transport.request("shutdown");
  child.emit("exit", 0);
  child.stdout.write('{"id":1,"result":{"closed":true}}\n');
  child.emit("close", 0);
  assert.deepEqual(await task, { closed: true });
  assert.equal(transport.pending.size, 0);
});

test("invalid envelopes cannot succeed or prevent the next reply", async t => {
  const { transport, child } = fixture(t);
  child.stdout.write("null\n");
  const bad = transport.request("session.status");
  child.stdout.write('{"id":1}\n');
  await assert.rejects(bad);
  const next = transport.request("session.status");
  child.stdout.write('{"id":2,"result":false}\n');
  assert.equal(await next, false);
});

test("an ambiguous confirmation cannot leave an untimed request pending", async t => {
  const { transport, child, events } = fixture(t);
  const request = transport.request("attachments.download").then(() => "success", () => "failed");
  child.stdout.write('{"id":1,"event":{"type":"turn_finished"},"result":true}\n');
  assert.equal(transport.pending.size, 0);
  assert.equal(await request, "failed");
  assert.deepEqual(events, []);
});

test("a malformed error object does not throw in the line reader", async t => {
  const { transport, child } = fixture(t);
  const request = transport.request("session.status");
  const failed = assert.rejects(request, /./);
  child.stdout.write('{"id":1,"error":{"toString":"not a function"}}\n');
  await failed;
});

test("a failed reply pipe rejects all pending calls and signals EOF to its engine", async t => {
  const { transport, child, events } = fixture(t);
  const done = Promise.allSettled([transport.request("maintenance.inspect"), transport.request("session.status")]);
  child.stdout.emit("error", new Error("read failed"));
  assert.equal(transport.pending.size, 0);
  assert.equal(child.stdin.writableEnded, true);
  assert.deepEqual((await done).map(row => row.status), ["rejected", "rejected"]);
  assert.deepEqual(events.map(row => row.type), ["engine_exit"]);
});

test("failure of the diagnostic pipe does not interrupt the response pipe", async t => {
  const { transport, child } = fixture(t);
  const result = transport.request("session.status");
  child.stderr.emit("error", new Error("diagnostic read failed"));
  child.stdout.write('{"id":1,"result":true}\n');
  assert.equal(await result, true);
});
