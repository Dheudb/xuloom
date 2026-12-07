const { _electron: electron } = require("playwright");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os"), http = require("node:http"), assert = require("node:assert/strict");
const root = path.resolve(__dirname, ".."), fixture = fs.mkdtempSync(path.join(os.tmpdir(), "xuloom-reconnect-"));
const data = path.join(fixture, "data"), config = path.join(fixture, "config"), home = path.join(fixture, "home");
for (const dir of [data, config, home]) fs.mkdirSync(dir);
let app, page, requests = 0;
const server = http.createServer((req, res) => {
  let raw = ""; req.on("data", chunk => raw += chunk); req.on("end", () => {
    const body = JSON.parse(raw);
    if (!body.stream) return res.writeHead(200, {"Content-Type":"application/json"}).end(JSON.stringify({choices:[{message:{role:"assistant",content:"memory"}}]}));
    requests++;
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    const chunk = (delta, finish_reason = null) => res.write("data: " + JSON.stringify({choices:[{index:0,delta,finish_reason}]}) + "\n\n");
    chunk({content: requests === 1 ? "BEFORE_ENGINE_EXIT" : "AFTER_EXPLICIT_SEND"});
    if (requests === 1) {
      const timer = setInterval(() => res.write(": alive\n\n"), 200); res.on("close", () => clearInterval(timer));
    } else { chunk({}, "stop"); res.end("data: [DONE]\n\n"); }
  });
});
(async () => { try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  fs.writeFileSync(path.join(config, "config.json"), JSON.stringify({model_provider:"openai",openai_model:"fixture",openai_api_key:"fixture",openai_base_url:`http://127.0.0.1:${server.address().port}/v1`}));
  const env = {...process.env, XULOOM_DATA_DIR:data, XULOOM_USER_DATA:data, XULOOM_CONFIG_DIR:config, HOME:home, USERPROFILE:home, XULOOM_TEST_HEADLESS:"1"};
  for (const key of ["ELECTRON_RUN_AS_NODE","XULOOM_DEV_URL","OPENAI_API_KEY","OPENAI_BASE_URL","ANTHROPIC_API_KEY"]) delete env[key];
  app = await electron.launch({executablePath:process.env.XULOOM_TEST_EXECUTABLE,args:process.env.XULOOM_TEST_EXECUTABLE?[]:[root],env});
  page = await app.firstWindow(); page.setDefaultTimeout(20000);
  await page.waitForFunction(() => document.querySelector(".new-task")?.disabled === false);
  await page.locator(".new-task").click();
  const input = page.getByRole("textbox", {name:"任务输入",exact:true});
  await input.fill("ORIGINAL_TASK"); await input.press("Enter");
  await page.getByText("BEFORE_ENGINE_EXIT",{exact:true}).waitFor();
  await input.fill("FOLLOWUP_DRAFT");
  await app.evaluate(() => {
    const children = process._getActiveHandles().filter(handle => handle.spawnargs?.includes("xuloom.desktop.bridge") && !handle.killed);
    if (!children.length) throw new Error("No isolated test bridge to terminate");
    children.at(-1).kill(); // Only a child of this isolated test Electron process.
  });
  await page.getByRole("button",{name:"重新连接",exact:true}).waitFor();
  assert(await page.getByRole("button",{name:"发送任务",exact:true}).isDisabled());
  assert.equal(await input.inputValue(), "FOLLOWUP_DRAFT");
  const stale = await page.evaluate(async () => {
    const id = document.querySelector(".session-item.active").getAttribute("data-session-id");
    try {await window.xuloom.invoke("prompt",{session:id,text:"MUST_NOT_RUN"});return "";} catch(error){return String(error);}
  });
  assert.match(stale,/会话引擎已断开/); assert(!stale.includes("请先打开项目"));
  await page.getByRole("button",{name:"重新连接",exact:true}).click();
  await page.waitForFunction(() => !document.querySelector(".session-error"));
  assert.equal(await input.inputValue(), "FOLLOWUP_DRAFT");
  assert.equal(requests,1,"Reconnection must not issue a model request");
  assert.equal(await page.locator(".message.user").count(),1,"Reconnection does not create or replay a user turn");
  await page.getByRole("button",{name:"发送任务",exact:true}).click();
  await page.getByText("AFTER_EXPLICIT_SEND",{exact:true}).waitFor();
  await page.waitForFunction(() => !document.querySelector(".send-button.stop"));
  assert.equal(requests,2);
  console.log("PASS: real isolated bridge exit, explicit reconnect, preserved draft/history, no automatic replay, manual send succeeds.");
} finally {if(app) await app.close(); server.closeAllConnections();server.close();}})().catch(error=>{console.error(error);process.exitCode=1;});
