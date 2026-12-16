const test = require("node:test");
const assert = require("node:assert/strict");
const { EngineTransport } = require("../electron/transport.cjs");

for (const reply of [null, {}, { closed: false }, { closed: "true" }, new Error("offline")]) {
  test("shutdown rejects " + JSON.stringify(reply) + " and allows retry", async () => {
    let calls = 0, ends = 0;
    const transport = Object.assign(Object.create(EngineTransport.prototype), {
      child: { stdin: { end() { ends++; } } }, exited: Promise.resolve(),
      request(method) {
        assert.equal(method, "shutdown");
        if (++calls > 1) return Promise.resolve({ closed: true });
        if (reply instanceof Error) throw reply;
        return Promise.resolve(reply);
      },
    });
    const first = transport.close();
    assert.equal(transport.close(), first);
    await assert.rejects(first);
    assert.equal(ends, 0);
    assert.equal(transport.closing, false);
    assert.ok(transport.closeError);
    await Promise.all([transport.close(), transport.close()]);
    assert.equal(calls, 2);
    assert.equal(ends, 1);
    assert.equal(transport.closeError, undefined);
  });
}
