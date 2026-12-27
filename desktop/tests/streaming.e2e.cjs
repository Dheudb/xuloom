const { _electron: electron } = require("playwright");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os"), http = require("node:http"), assert = require("node:assert/strict");
const { atomicJSON } = require("../electron/catalog.cjs");
const root = path.resolve(__dirname, ".."), fixture = fs.mkdtempSync(path.join(os.tmpdir(), "xuloom-streaming-"));
const data = path.join(fixture, "data"), config = path.join(fixture, "config"), home = path.join(fixture, "home");
for (const dir of [data, config, home]) fs.mkdirSync(dir);
atomicJSON(path.join(data, "workbench.json"), { projects: [] });
let app, page, releaseFinish;
const calls = {}, failures = [];
const server = http.createServer((req, res) => {
  let raw = ""; req.on("data", c => raw += c);
  req.on("end", () => {
    const body = JSON.parse(raw);
    if (!body.stream) return res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({ choices: [{ message: { role: "assistant", content: "memory" } }] }));
    const taskMessage = [...body.messages].reverse().find(m => m.role === "user" && typeof m.content === "string" && m.content.includes("STREAM_"))?.content || "";
    const task = taskMessage.match(/STREAM_[A-Z]+/g)?.at(-1);
    calls[task] = (calls[task] || 0) + 1;
    if (["STREAM_HEADERS", "STREAM_ENGLISH", "STREAM_STOP"].includes(task)) return; // Deliberately never send headers.
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    const chunk = (delta, finish_reason = null) => res.write("data: " + JSON.stringify({ id: "fixture", choices: [{ index: 0, delta, finish_reason }] }) + "\n\n");
    if (task === "STREAM_FINISH") {
      chunk({ content: "VISIBLE_BEFORE_FINISH" });
      releaseFinish = () => chunk({}, "stop"); // Leave socket open even after finish marker.
    } else if (task === "STREAM_REASONING") {
      let n = 0;
      chunk({ reasoning_content: "PRIVATE_REASONING" });
      const timer = setInterval(() => {
        if (++n < 5) chunk({ reasoning_content: "PRIVATE_REASONING" });
        else { clearInterval(timer); chunk({ content: "REASONING_DONE" }); chunk({}, "stop"); res.end("data: [DONE]\n\n"); }
      }, 180);
      res.on("close", () => clearInterval(timer));
    } else if (task === "STREAM_SLOW") {
      res.flushHeaders();
      const timer = setTimeout(() => { chunk({ content: "SLOW_REPLY" }); chunk({}, "stop"); res.end("data: [DONE]\n\n"); }, 2400);
      res.on("close", () => clearTimeout(timer));
    } else if (task === "STREAM_IDLE") {
      chunk({ content: "RETAIN_THIS_PARTIAL" });
      const timer = setInterval(() => res.write('data: {"id":"fixture","choices":[]}\n\n: keepalive\n\n'), 60);
      res.on("close", () => clearInterval(timer));
    } else if (task === "STREAM_RESET" || task === "STREAM_LIMIT") {
      const reset = task === "STREAM_RESET";
      const prefix = reset ? "断线前的正文" : "达到上限前的正文";
      if (calls[task] === 1) {
        chunk({ content: prefix });
        if (reset) return setTimeout(() => res.destroy(), 140);
        chunk({}, "length");
      } else {
        if (calls[task] !== 2 || (reset && body.tools?.length)) failures.push("Unexpected recovery request " + task);
        if (!body.messages.some(m => m.role === "assistant" && JSON.stringify(m.content).includes(prefix))) {
          failures.push("Missing saved prefix " + task);
        }
        chunk({ content: "接着写完。" });
        chunk({}, "stop");
      }
      res.end("data: [DONE]\n\n");
    } else if (task === "STREAM_DROPPED") {
      chunk({ content: "DROPPED_PARTIAL" }); res.end();
    } else { failures.push("Unexpected task " + task); res.end(); }
  });
});
async function launch() {
  const env = { ...process.env, XULOOM_DATA_DIR: data, XULOOM_USER_DATA: data, XULOOM_CONFIG_DIR: config, XULOOM_SKILLS_PATHS: "", USERPROFILE: home, HOME: home, XULOOM_TEST_HEADLESS: "1" };
  for (const key of ["ELECTRON_RUN_AS_NODE", "XULOOM_DEV_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "XULOOM_MODEL_PROVIDER"]) delete env[key];
  app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env, timeout: 30000 });
  page = await app.firstWindow(); page.setDefaultTimeout(15000); page.on("pageerror", e => failures.push(e.message));
  await page.waitForFunction(() => document.querySelector(".new-task")?.disabled === false);
}
async function send(text) {
  await page.getByRole("textbox", { name: "任务输入" }).fill(text);
  await page.getByRole("button", { name: "发送任务", exact: true }).click();
}
async function idle() { await page.waitForFunction(() => !document.querySelector(".send-button.stop")); }
(async () => {
  try {
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    atomicJSON(path.join(config, "config.json"), { model_provider: "openai", openai_model: "fixture", openai_api_key: "fixture", openai_base_url: `http://127.0.0.1:${server.address().port}/v1`,
      stream_first_response_timeout_sec: 3.5, stream_idle_timeout_sec: 2, stream_end_grace_sec: .1 });
    await launch(); await page.locator(".new-task").click(); await page.locator(".session-item.active").waitFor();
    await send("STREAM_FINISH");
    await page.getByText("VISIBLE_BEFORE_FINISH", { exact: true }).waitFor();
    assert(await page.getByRole("button", { name: "停止任务", exact: true }).isVisible(), "Text is visible while response is still streaming");
    releaseFinish(); await idle();
    assert.equal(await page.locator(".turn-process").last().getAttribute("data-turn-status"), "completed");
    await send("STREAM_REASONING"); await page.locator('.turn-process').filter({ hasText: "模型正在思考" }).waitFor();
    await page.getByText("REASONING_DONE", { exact: true }).waitFor(); await idle();
    assert(!(await page.locator("body").innerText()).includes("PRIVATE_REASONING"));
    for (const [task, answer] of [["STREAM_LIMIT", "达到上限前的正文接着写完。"], ["STREAM_RESET", "断线前的正文接着写完。"]]) {
      await send(task);
      await page.getByText(answer, { exact: true }).waitFor();
      await idle();
      assert.equal(calls[task], 2);
    }
    await send("STREAM_IDLE"); await page.getByText("RETAIN_THIS_PARTIAL", { exact: true }).waitFor();
    await page.getByRole("alert").filter({ hasText: /连续 2 秒没有新的文本/ }).waitFor(); await idle();
    assert.equal(await page.locator(".turn-process").last().getAttribute("data-turn-status"), "error");
    await page.getByRole("button", { name: "继续执行", exact: true }).waitFor();
    assert.equal(calls.STREAM_IDLE, 1, "Stalled requests must not silently replay");
    await send("STREAM_DROPPED"); await page.getByRole("alert").filter({ hasText: /收到结束标记前断开/ }).waitFor(); await idle();
    await page.getByText("DROPPED_PARTIAL", { exact: true }).waitFor();
    await send("STREAM_SLOW");
    await page.getByText(/响应比预期更久，仍在等待/).waitFor();
    await page.getByText("SLOW_REPLY", { exact: true }).waitFor(); await idle();
    assert.equal(calls.STREAM_SLOW, 1);
    await send("STREAM_HEADERS"); await page.locator('.turn-process').filter({ hasText: "等待接口响应" }).waitFor();
    await page.getByRole("alert").filter({ hasText: /首个有效响应超过 3.5 秒/ }).waitFor(); await idle();
    await send("STREAM_STOP"); await page.locator('.turn-process').filter({ hasText: "等待接口响应" }).last().waitFor();
    const stop = page.getByRole("button", { name: "停止任务", exact: true });
    assert(await stop.isEnabled()); await stop.click({ force: true }); await idle();
    assert.equal(await page.locator(".turn-process").last().getAttribute("data-turn-status"), "cancelled");
    await app.close(); app = null; await launch();
    for (const text of ["达到上限前的正文接着写完。", "断线前的正文接着写完。"]) {
      await page.getByText(text, { exact: true }).waitFor();
      assert.equal(await page.getByText(text, { exact: true }).count(), 1);
    }
    await page.getByText("RETAIN_THIS_PARTIAL", { exact: true }).waitFor();
    await page.getByText("DROPPED_PARTIAL", { exact: true }).waitFor();
    assert((await page.locator('[title*="首个文本"]').count()) >= 1);
    const records = fs.readdirSync(path.join(data, "history")).flatMap(group => {
      const sessions = path.join(data, "history", group, "sessions");
      return fs.existsSync(sessions) ? fs.readdirSync(sessions).filter(f => f.endsWith(".json")).map(f => JSON.parse(fs.readFileSync(path.join(sessions, f), "utf8"))) : [];
    });
    assert(records.some(record => record.metadata?.turn_traces?.some(trace =>
      trace.modelStreams?.some(stream => stream.status === "completed" && stream.reasoningChunks === 5))));
    // Compatible thinking APIs require their protocol content on subsequent turns.
    // Keep it only in the private protocol field, never in visible content or traces.
    assert(records.some(record => record.messages?.some(message => message._openai_reasoning?.content?.includes("PRIVATE_REASONING"))));
    const publicRecords = JSON.stringify(records, (key, value) => key === "_openai_reasoning" ? undefined : value);
    assert(!publicRecords.includes("PRIVATE_REASONING"));
    await page.getByRole("button", { name: "设置与模型" }).click();
    await Promise.all([page.waitForEvent("load"), page.getByRole("combobox", { name: "界面语言 / Language" }).selectOption("en")]);
    await page.waitForFunction(() => document.querySelector(".new-task")?.disabled === false);
    await page.locator(".new-task").click();
    await page.locator(".session-item.active").waitFor();
    await page.getByRole("textbox", { name: "Task input" }).fill("STREAM_ENGLISH");
    await page.getByRole("button", { name: "Send task", exact: true }).click();
    await page.getByText(/Taking longer than expected/).waitFor();
    await page.getByRole("alert").filter({ hasText: /No initial model response after 3\.5 seconds/ }).waitFor();
    assert.equal(calls.STREAM_ENGLISH, 1, "The timeout must not replay the request");
    assert.deepEqual(failures, []);
    console.log("PASS: slow response notice in Chinese and English, delayed success without replay, timeout, stop, and persisted partial output.");
  } finally { if (app) await app.close().catch(() => {}); server.closeAllConnections(); server.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
