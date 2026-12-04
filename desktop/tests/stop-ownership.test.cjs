const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
// Exercise the production event handler without launching a user desktop.
const source = fs.readFileSync(path.join(__dirname, "../electron/main.cjs"), "utf8");
const handler = source.slice(source.indexOf("function send(id, payload) {"), source.indexOf("let tickingSchedules = false;"));
test("Electron keeps session ownership through failed stop cleanup", () => {
  const session = {busy:true, workers:new Map()}, sessions = new Map([["one",session]]);
  const context = {sessions, window:null, browserCaptures:{cancel(){}}, broadcastCatalog(){}};
  vm.createContext(context); vm.runInContext(handler, context);
  const send = payload => context.send("one", payload);
  send({type:"stop_state",status:"running"});
  send({type:"turn_finished"});
  assert.equal(session.busy,true);
  send({type:"stop_state",status:"failed"});
  send({type:"operation_finished"});
  assert.equal(session.busy,true);
  send({type:"stop_state",status:"completed"});
  assert.equal(session.busy,false);
  send({type:"managed_turn_started"});
  assert.equal(session.busy,true);
  send({type:"turn_finished"});
  assert.equal(session.busy,false);
});
