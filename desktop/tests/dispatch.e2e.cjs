const { _electron: electron } = require("playwright");
const { fixtureEnv } = require("./e2e-env.cjs");
const { atomicJSON } = require("../electron/catalog.cjs");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os"), assert = require("node:assert/strict");
const http = require("node:http");

async function main() {
  const root = path.resolve(__dirname, "..");
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), "xl-dispatch-"));
  const data = path.join(fixture, "data"), config = path.join(fixture, "config"), project = path.join(fixture, "project");
  for (const dir of [data, config, project]) fs.mkdirSync(dir);
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", chunk => raw += chunk);
    req.on("end", () => {
      const body = JSON.parse(raw);
      if (!body.stream) return res.writeHead(200, {"Content-Type":"application/json"}).end(JSON.stringify({choices:[{message:{role:"assistant",content:"memory"}}]}));
      requests.push(body);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      const send = (delta, finish_reason) => res.write("data: " + JSON.stringify({choices:[{index:0,delta,finish_reason}]}) + "\n\n");
      send({content:"ACKNOWLEDGED"}, null);
      send({}, "stop");
      res.end("data: [DONE]\n\n");
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  let app;
  try {
    atomicJSON(path.join(data, "workbench.json"), { projects: [], defaultDirectory: project });
    atomicJSON(path.join(config, "config.json"), { model_provider: "openai", openai_model: "fixture", openai_api_key: "fixture", openai_base_url: "http://127.0.0.1:"+server.address().port+"/v1" });
    const env = fixtureEnv({ data, config, home: path.join(fixture, "home") });
    app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env });
    const page = await app.firstWindow();
    page.setDefaultTimeout(15000);
    // Delay the acknowledgement from a real engine while the next draft is saved.
    await app.evaluate(({app}) => {
      const local=process.getBuiltinModule("module").createRequire(app.getAppPath()+"/package.json");
      const proto=local("./electron/transport.cjs").EngineTransport.prototype;
      const original=proto.request;
      proto.request=async function(method,params) {
        const value=await original.call(this,method,params);
        if (method==="prompt" && params.text==="DELAY_ACK") await new Promise(resolve => {globalThis.finishAck=resolve;});
        return value;
      };
    });
    await page.locator(".new-task").click();
    const input = page.getByRole("textbox", { name: "任务输入" });
    const send = page.getByRole("button", {name:"发送任务", exact:true});
    await input.fill("FIRST_DRAFT");
    await app.evaluate(({ipcMain}) => {
      const original = ipcMain._invokeHandlers.get("workbench:invoke");
      ipcMain.removeHandler("workbench:invoke");
      ipcMain.handle("workbench:invoke", async (event, method, params) => {
        if (method === "prompt" && params.text === "FIRST_DRAFT") {
          await new Promise(resolve => { globalThis.releasePrompt = resolve; });
          throw Error("NOT_ACCEPTED");
        }
        const result = await original(event,method,params);
        if (method === "prompt" && params.text === "DELAY_ACK") globalThis.afterAck();
        return result;
      });
    });
    await send.click();
    await input.fill("NEXT_DRAFT");
    await app.evaluate(() => globalThis.releasePrompt());
    await page.locator(".session-error").filter({hasText:"NOT_ACCEPTED"}).waitFor();
    assert.equal(await input.inputValue(),"FIRST_DRAFT\nNEXT_DRAFT");
    assert.equal(await page.locator(".message.user").count(),0);
    assert.equal(requests.length,0);
    await app.evaluate(({ app }) => {
      const local = process.getBuiltinModule("module").createRequire(app.getAppPath()+"/package.json");
      const proto = local("./electron/catalog.cjs").SessionCatalog.prototype;
      const original = proto.updateSpec;
      proto.updateSpec = function(row, patch) {
        if (patch.title === "AFTER_ACCEPT") {
          proto.updateSpec = original;
          throw Error("METADATA_FAILURE");
        }
        return original.call(this,row,patch);
      };
    });
    await input.fill("AFTER_ACCEPT");
    await send.click();
    await page.getByText("ACKNOWLEDGED",{exact:true}).last().waitFor();
    await page.waitForFunction(() => !document.querySelector(".send-button.stop"));
    assert((await page.locator("body").innerText()).includes("METADATA_FAILURE"));
    assert.equal(await input.inputValue(),"");
    assert.equal(requests.length,1);
    assert.equal(await page.locator(".message.user").count(),1);
    await input.fill("DELAY_ACK");
    await send.click();
    await page.getByText("ACKNOWLEDGED",{exact:true}).nth(1).waitFor();
    await input.fill("KEEP_NEWER_DRAFT");
    const id=await page.locator(".session-item.active").getAttribute("data-session-id");
    await page.evaluate(id => window.xuloom.invoke("session.update",{id,patch:{draft:"KEEP_NEWER_DRAFT"}}),id);
    await app.evaluate(()=>new Promise(resolve => {
      globalThis.afterAck = resolve;
      globalThis.finishAck();
    }));
    await page.waitForFunction(()=>!document.querySelector(".send-button.stop"));
    const latest=await page.evaluate(async id=>{
      const snapshot=await window.xuloom.invoke("catalog.refresh",{});
      return [...snapshot.standalone, ...snapshot.projects.flatMap(p=>p.sessions)].find(s=>s.id===id)?.draft;
    },id);
    assert.equal(latest,"KEEP_NEWER_DRAFT","Late acknowledgement cannot clear an already saved follow-up");
    console.log("PASS: rejected dispatch preserves both drafts; metadata failure after acceptance never requeues or conceals the answer");
  } finally {
    if (app) await app.close();
    server.closeAllConnections();
    server.close();
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
