const test = require("node:test");
const assert = require("node:assert/strict");
const state = import("../src/state.ts");
const initial = {
  id: "one",
  project: "/project",
  config: { provider: "openai", model: "test", baseUrl: "", hasKey: false },
  capabilities: { skills: [], agents: [], settings: {} },
  sessions: [],
  history: [],
};

test('command activity preserves observed facts and stamps renderer receipt time', async () => {
  const { createSession, applyEvent } = await state;
  const start = Date.now();
  const command = { id: 'owned', owner: 'agent', status: 'running', started_at: 100,
    last_output_at: null, activity: { elapsed_ms: 500, output_idle_ms: 500, output_bytes: 0, progress: 'unknown' } };
  const session = applyEvent(createSession(initial), { session: 'one', type: 'command_status', command });
  assert.deepEqual(session.commands.owned.activity, command.activity);
  assert(session.commands.owned.receivedAt >= start && session.commands.owned.receivedAt <= Date.now());
  assert.equal(session.commands.owned.last_output_at, null);
  assert.equal(command.receivedAt, undefined);
});

test('legacy command events do not fabricate output activity', async () => {
  const { createSession, applyEvent } = await state;
  const session = applyEvent(createSession(initial), { session: 'one', type: 'command_status',
    command: { id: 'legacy', owner: 'agent', status: 'running' } });
  assert.equal(session.commands.legacy.activity, undefined);
  const exited = applyEvent(session, { session: 'one', type: 'engine_exit' });
  assert.equal(exited.commands.legacy.status, 'interrupted');
});

test("worker-dependent streaming drafts stay in process until final synthesis", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  let session = beginTurn(createSession(initial), "Task");
  const trace = {id:"turn",status:"running",steps:[],outputChannel:"commentary",pendingText:""};
  session = applyEvent(session, {session:"one",type:"turn_trace",trace});
  session = applyEvent(session, {session:"one",type:"text_delta",channel:"commentary",text:"Preliminary "});
  session = applyEvent(session, {session:"one",type:"text_delta",channel:"commentary",text:"findings"});
  assert.equal(session.messages.at(-1).text, "");
  assert.equal(session.messages.at(-1).trace.pendingText, "Preliminary findings");
  session = applyEvent(session, {session:"one",type:"turn_trace",trace:{...trace,pendingText:"",steps:[{kind:"text",text:"Preliminary findings"}]}});
  session = applyEvent(session, {session:"one",type:"turn_trace",trace:{...trace,outputChannel:"answer",pendingText:"Final synthesis"}});
  assert.equal(session.messages.at(-1).text,"Final synthesis");
  session = applyEvent(session, {session:"one",type:"final",text:"Final synthesis"});
  assert.equal(session.messages.at(-1).text,"Final synthesis");
});
test("queued input is applied once and late acknowledgements cannot restore it", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  const input = {id: "additional", text: "change direction"};
  let session = beginTurn(createSession(initial), "original");
  session = applyEvent(session, {session: "one", type: "user_input_queued", input});
  session = applyEvent(session, {session: "one", type: "user_input_queued", input});
  assert.equal(session.pendingInputs.length, 1);
  const delivered = {session: "one", type: "user_input_applied", inputs: [input]};
  session = applyEvent(session, delivered);
  session = applyEvent(session, delivered);
  session = applyEvent(session, {session: "one", type: "user_input_queued", input});
  assert.equal(session.pendingInputs.length, 0);
  assert.deepEqual(session.messages.filter(m => m.role === "user").map(m => m.text), ["original", "change direction"]);
  assert.equal(session.streamIndex, session.messages.length - 1);
  assert.equal(session.busy, true);
  const other = {id: "withdrawn", text: "never deliver"};
  session = applyEvent(session, {session: "one", type: "user_input_queued", input: other});
  session = applyEvent(session, {session: "one", type: "user_input_withdrawn", id: other.id});
  assert.equal(session.pendingInputs.length, 0);
});
test("a failed request removes its empty assistant placeholder and Rich tags", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  const session = applyEvent(beginTurn(createSession(initial), "hello"), {
    session: "one", type: "turn_error", message: "[bold red]API Loop Exception:[/bold red] Connection error.",
  });
  assert.deepEqual(session.messages, [{ role: "user", text: "hello" }]);
  assert.equal(session.error, "API Loop Exception: Connection error.");
});
test("permission changes preserve the active draft and other session state", async () => {
  const { createSession, applyEvent } = await state;
  const session = { ...createSession(initial), draft: "keep", busy: true };
  assert.equal(session.permissionMode, "ask");
  const changed = applyEvent(session, { session: "one", type: "permission_mode_changed", permissionMode: "full" });
  assert.equal(changed.permissionMode, "full");
  assert.equal(changed.draft, "keep");
  assert.equal(changed.busy, true);
  assert.equal(applyEvent(changed, { session: "one", type: "permission_mode_changed", permissionMode: "invalid" }), changed);
});
test("events cannot alter another project session", async () => {
  const { createSession, applyEvent } = await state;
  const session = createSession(initial);
  assert.equal(
    applyEvent(session, {
      session: "two",
      type: "turn_error",
      message: "wrong session",
    }),
    session,
  );
});
test("streaming and final answer share one assistant message", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  let session = beginTurn(createSession(initial), "hello");
  session = applyEvent(session, {
    session: "one",
    type: "text_delta",
    text: "part",
  });
  session = applyEvent(session, {
    session: "one",
    type: "final",
    text: "complete",
  });
  session = applyEvent(session, { session: "one", type: "turn_finished" });
  assert.equal(session.messages.length, 2);
  assert.equal(session.messages[1].text, "complete");
  assert.equal(session.busy, false);
});

test("resumed output stays in the original response without a synthetic user prompt", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  let session = beginTurn(createSession(initial), "original");
  session = applyEvent(session, { session: "one", type: "turn_trace", trace: {
    id: "same", userMessageId: "human", status: "cancelled", steps: [], answer: "Partial " } });
  session = applyEvent(session, { session: "one", type: "turn_cancelled" });
  session = applyEvent(session, { session: "one", type: "turn_resumed", trace: {
    id: "same", userMessageId: "human", status: "running", steps: [], pendingText: "Partial " } });
  session = applyEvent(session, { session: "one", type: "text_delta", text: "continued" });
  assert.equal(session.messages[1].text, "Partial continued");
  session = applyEvent(session, { session: "one", type: "final", text: "Partial continued" });
  session = applyEvent(session, { session: "one", type: "turn_finished" });
  assert.equal(session.messages.length, 2);
  assert.equal(session.messages[0].id, "human");
  assert.equal(session.messages[1].trace.id, "same");
  assert.equal(session.busy, false);
});
test("parallel approvals resolve individually", async () => {
  const { createSession, applyEvent } = await state;
  let session = createSession(initial);
  session = applyEvent(session, {
    session: "one",
    type: "permission",
    requestId: "a",
  });
  session = applyEvent(session, {
    session: "one",
    type: "permission",
    requestId: "b",
  });
  session = applyEvent(session, {
    session: "one",
    type: "interaction_resolved",
    requestId: "a",
  });
  assert.deepEqual(
    session.interactions.map((item) => item.requestId),
    ["b"],
  );
});
test("worker completion preserves task identity and model", async () => {
  const { createSession, applyEvent } = await state;
  let session = createSession(initial);
  session = applyEvent(session, {
    session: "one",
    type: "subagent_status",
    agent: {
      agent_id: "a",
      status: "running",
      model: "review",
      task: "inspect",
    },
  });
  session = applyEvent(session, {
    session: "one",
    type: "subagent_status",
    agent: { agent_id: "a", status: "completed", result: "done" },
  });
  assert.equal(session.workers.length, 1);
  assert.equal(session.workers[0].model, "review");
  assert.equal(session.workers[0].result, "done");
});

test("engine loss clears live worker spinners without changing completed results", async () => {
  const { createSession, applyEvent } = await state;
  const previous = { ...createSession(initial), busy: true, workers: [
    { agent_id: "live", status: "running" }, { agent_id: "waiting", status: "queued" },
    { agent_id: "done", status: "completed", result: "kept" }], commands: { shell: { id: "shell", status: "running", owner: "main" } } };
  const result = applyEvent(previous, { session: "one", type: "engine_exit", message: "SSH result unconfirmed" });
  assert.deepEqual(result.workers.map(worker => worker.status), ["interrupted", "interrupted", "completed"]);
  assert.equal(result.workers[2].result, "kept");
  assert.equal(result.commands.shell.status, "interrupted");
  assert.equal(result.busy, false);assert.equal(previous.workers[0].status, "running");
  assert.equal(applyEvent(previous, { session: "one", type: "turn_error", message: "parent turn failed" }).workers, previous.workers);
});

test("receipts keep execution and delivery separate on the activity panel", async () => {
  const { createSession, applyEvent } = await state;
  for (const [outcome, expected] of Object.entries({ success: "completed", failed: "error", not_executed: "error",
    cancelled: "cancelled", uncertain: "uncertain", interrupted: "interrupted", running: "background" })) {
    const session = applyEvent(createSession(initial), { session: "one", type: "tool_result", tool_use_id: "r",
      result: "Error: literal text", execution_status: outcome, delivery_status: "failed", execution_started: false,
      error_code: "artifact_delivery_failure", is_error: outcome === "success" });
    const row = session.tools[0];
    assert.equal(row.status, expected);
    assert.equal(row.execution_status, outcome);
    assert.equal(row.delivery_status, "failed");
    assert.equal(row.execution_started, false);
    assert.equal(row.error_code, "artifact_delivery_failure");
  }
});

test("reused tool IDs cannot carry an earlier result into the new activity", async () => {
  const { createSession, applyEvent } = await state;
  const finished = applyEvent(createSession(initial), { session: "one", type: "tool_result", tool_use_id: "r",
    result: "stale", execution_status: "failed", error_code: "failure" });
  const next = applyEvent(finished, { session: "one", type: "tool_started", tool_use_id: "r", timestamp: 3040 });
  assert.equal(next.tools.length, 2);
  assert.equal(next.tools[0].result, "stale");
  assert.equal(next.tools[1].result, undefined);
  assert.equal(next.tools[1].error_code, undefined);
  assert.equal(next.tools[1].startedAt, 3040);
});

test("activity handles out-of-order events and identical child tool IDs", async () => {
  const { createSession, applyEvent } = await state;
  let session = createSession(initial);
  session = applyEvent(session, { session: "one", type: "tool_started", tool_use_id: "same", tool_name: "bash_tool", input: { command: "echo main" }, timestamp: 1000 });
  session = applyEvent(session, { session: "one", type: "tool_started", agent_id: "child", tool_use_id: "same", tool_name: "bash_tool", input: { command: "echo child" }, timestamp: 1100 });
  session = applyEvent(session, { session: "one", type: "tool_result", tool_use_id: "same", result: "main result", timestamp: 2000 });
  session = applyEvent(session, { session: "one", type: "tool_scheduled", tool_use_id: "same", tool_name: "bash_tool" });
  assert.equal(session.tools.length, 2);
  assert.equal(session.tools[0].status, "completed");
  assert.equal(session.tools[0].name, "bash_tool");
  assert.equal(session.tools[0].input.command, "echo main");
  assert.equal(session.tools[1].status, "running");
  assert.equal(session.tools[1].agentId, "child");
  session = applyEvent(session, { session: "one", type: "turn_cancelled" });
  assert.equal(session.tools[1].status, "cancelled");
  assert.equal(session.tools[0].status, "completed");
});

test("workers keep batch order and original start time when results arrive out of order", async () => {
  const { createSession, applyEvent } = await state;
  let session = createSession(initial);
  for (const agent_id of ["a", "b", "c"]) session = applyEvent(session, { session: "one", type: "subagent_status", agent: { agent_id, status: "running", phase: "starting", started_at: 1000 } });
  session = applyEvent(session, { session: "one", type: "subagent_status", agent: { agent_id: "b", status: "running", phase: "running" } });
  session = applyEvent(session, { session: "one", type: "subagent_status", agent: { agent_id: "b", status: "completed", finished_at: 2000 } });
  assert.deepEqual(session.workers.map((worker) => worker.agent_id), ["a", "b", "c"]);
  assert.equal(session.tools.find((tool) => tool.id === "agent:b").startedAt, 1000);
  assert.equal(session.tools.find((tool) => tool.id === "agent:b").finishedAt, 2000);
});

test("only the resolved approval changes its activity state", async () => {
  const { createSession, applyEvent } = await state;
  let session = createSession(initial);
  for (const id of ["a", "b"]) {
    session = applyEvent(session, { session: "one", type: "tool_started", tool_use_id: id, tool_name: "file_write_tool" });
    session = applyEvent(session, { session: "one", type: "permission", requestId: id, request: { classifier_input: { tool_use_id: id, agent_role: "main" } } });
  }
  session = applyEvent(session, { session: "one", type: "interaction_resolved", requestId: "a" });
  assert.deepEqual(session.tools.map((tool) => tool.status), ["running", "waiting"]);
});

test("settled turn traces survive final replacement and remain isolated per question", async () => {
  const { createSession, beginTurn, applyEvent } = await state;
  let session = beginTurn(createSession(initial), "first");
  session = applyEvent(session, { session: "one", type: "text_delta", text: "working" });
  const trace = { id: "first", status: "completed", elapsedMs: 8000, steps: [{ kind: "text", text: "working" }], answer: "done" };
  session = applyEvent(session, { session: "one", type: "turn_trace", trace });
  session = applyEvent(session, { session: "one", type: "final", text: "done" });
  session = applyEvent(session, { session: "one", type: "turn_finished" });
  assert.equal(session.messages[1].trace.elapsedMs, 8000);
  session = beginTurn(session, "second");
  assert.deepEqual(session.messages[1].trace, trace);
  assert.deepEqual(session.messages[3].trace.steps, []);
});

test("stop cleanup keeps the stop control available after turn completion and failure", async () => {
  const {createSession, beginTurn, applyEvent} = await state;
  for (const type of ["turn_cancelled", "turn_finished", "turn_error", "operation_finished"]) {
    let session = beginTurn(createSession(initial), "work");
    const send = (type, extra = {}) => {session = applyEvent(session, {session:"one", type, ...extra});};
    send("stop_state", {status:"running"});
    send(type, {message:"partial failure"});
    assert.equal(session.busy, true, type);
    send("stop_state", {status:"failed", message:"backend stop failed"});
    assert.equal(session.busy, true);
    assert.equal(session.stopping, true);
    send("stop_state", {status:"running"});
    send("stop_state", {status:"completed"});
    assert.equal(session.busy, false);
    assert.equal(session.stopping, false);
  }
  let session = applyEvent(createSession(initial), {session:"one",type:"stop_state",status:"failed"});
  session = applyEvent(session, {session:"one",type:"engine_exit",message:"closed"});
  assert.equal(session.busy, false);
  assert.equal(session.stopping, false);
});


test("engine exit remains disconnected after another failed request and records diagnostic", async () => {
  const {createSession, beginTurn, applyEvent} = await state;
  let session = beginTurn(createSession(initial), "work");
  session = {...session, draft:"unsent follow-up"};
  session = applyEvent(session, {session:"one",type:"engine_exit",message:"Python exited (9)",exitCode:9});
  assert.equal(session.disconnected, true);
  assert.equal(session.errorAction, "reconnect");
  assert.equal(session.draft, "unsent follow-up");
  assert(session.logs.includes("Python exited (9)"));
  session = applyEvent(session, {session:"one",type:"turn_error",message:"stale RPC"});
  assert.equal(session.disconnected, true);
  assert.equal(session.errorAction, "reconnect");
});

test("editing a sent turn restores the unrelated draft and its own attachments", async () => {
  const { createSession, applyEvent } = await state;
  const original = { ...createSession(initial), editingId: "old", draftBeforeEdit: "next step", attachmentsBeforeEdit: [{id:"mine"}] };
  const restarted = applyEvent(original, { session: "one", type: "turn_restarted", text: "edit", attachments: [{id:"edited"}], history: [] });
  assert.equal(restarted.draft, "next step");
  assert.deepEqual(restarted.attachments, [{id:"mine"}]);
  assert.deepEqual(restarted.messages[0].attachments, [{id:"edited"}]);
  assert.equal(restarted.draftBeforeEdit, undefined);
  assert.equal(restarted.attachmentsBeforeEdit, undefined);
});

test("a rejected submission removes only its placeholder and keeps both drafts and attachments", async () => {
  const { createSession, beginTurn, rejectedPrompt } = await state;
  const before = { ...createSession(initial), draft: "  original ", attachments: [{id:"a"}] };
  const next = { ...beginTurn(before, "original"), draft: "next", attachments: [{id:"b"}] };
  const result = rejectedPrompt(next, before, "original", Error("refused"));
  assert.equal(result.draft, "  original \nnext");
  assert.deepEqual(result.attachments, [{id:"a"},{id:"b"}]);
  assert.deepEqual(result.messages, []);
  assert.equal(result.busy, false);
  const other = {...next,id:"other"};
  assert.equal(rejectedPrompt(other, before, "original", Error("refused")),other);
  const accepted = { ...next, streamIndex:null, busy:false };
  assert.equal(rejectedPrompt(accepted, before, "original", Error("late")),accepted);
});

test("reopening the composer while editing restores the draft to return to", async () => {
  const { createSession, draftPatch } = await state;
  const session = createSession({...initial, savedDraft: "edit", savedDraftEditId:"msg",
    savedDraftBeforeEdit:"return", savedAttachmentsBeforeEdit:[{id:"attached"}]});
  assert.equal(session.draftBeforeEdit,"return");
  assert.deepEqual(draftPatch(session),{draft:"edit",draftEditId:"msg",draftAttachments:[],
    draftBeforeEdit:"return",draftAttachmentsBeforeEdit:["attached"]});
});
