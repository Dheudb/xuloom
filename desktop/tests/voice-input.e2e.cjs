const { _electron: electron } = require("playwright");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os"), http = require("node:http"), assert = require("node:assert/strict");
const root = path.resolve(__dirname, ".."), fixture = fs.mkdtempSync(path.join(os.tmpdir(), "xuloom-voice-"));
const data = path.join(fixture, "data"), config = path.join(fixture, "config"), home = path.join(fixture, "home");
for (const directory of [data, config, home]) fs.mkdirSync(directory);
const chatRequests = [], audioRequests = [], errors = [];
let app, page, releaseDelayed, transcriptionCount = 0;
const text = message => typeof message.content === "string" ? message.content : JSON.stringify(message.content);
function json(response, value) { response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(value)); }
const server = http.createServer((request, response) => {
  const chunks = [];
  request.on("data", chunk => chunks.push(chunk));
  request.on("end", async () => {
    const raw = Buffer.concat(chunks);
    if (request.url === "/v1/audio/transcriptions") {
      transcriptionCount++;
      assert.equal(request.headers.authorization, "Bearer VOICE_FIXTURE_KEY");
      assert.match(request.headers["content-type"], /^multipart\/form-data; boundary=/);
      assert(raw.includes(Buffer.from("RIFF")) && raw.includes(Buffer.from("WAVE")), "The request contains a WAV recording");
      assert(raw.includes(Buffer.from("command.wav")));
      audioRequests.push(raw);
      if (transcriptionCount === 2) await new Promise(resolve => { releaseDelayed = resolve; });
      json(response, { text: transcriptionCount === 1 ? "VOICE_COMMAND" : transcriptionCount === 2 ? "LATE_VOICE" : transcriptionCount === 3 ? "VOICE_FAILURE" : "VOICE_ATTACHMENT" });
      return;
    }
    const body = JSON.parse(raw.toString()); chatRequests.push(body);
    const human = body.messages.filter(message => message.role === "user").map(text).join("\n");
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    const chunk = (delta, finish = null) => response.write("data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: finish }] }) + "\n\n");
    if (human.includes("VOICE_ATTACHMENT")) {
      chunk({ content: "VOICE_TEXT_ONLY" }); chunk({}, "stop"); response.end("data: [DONE]\n\n");
    } else if (human.includes("VOICE_COMMAND") || human.includes("TYPED_COMMAND")) {
      chunk({ content: human.includes("VOICE_COMMAND") ? "VOICE_DONE" : "TYPED_DONE" });
      chunk({}, "stop"); response.end("data: [DONE]\n\n");
    } else {
      chunk({ content: "PARTIAL" });
      const timer = setInterval(() => response.write(": alive\n\n"), 200);
      response.on("close", () => clearInterval(timer));
    }
  });
});
async function installAudioFixture() {
  await page.evaluate(() => {
    window.__voiceStreams = []; window.__voiceContexts = [];
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: {
      getUserMedia: async () => {
        const track = new EventTarget();
        const stream = { stopped: false, getTracks: () => [track] };
        track.stop = () => { stream.stopped = true; };
        window.__voiceStreams.push(stream); return stream;
      },
    } });
    window.AudioContext = class {
      constructor() { this.sampleRate = 16000; this.destination = {}; this.closed = false; window.__voiceContexts.push(this); }
      async resume() {}
      async close() { this.closed = true; }
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
      createScriptProcessor() {
        const processor = { onaudioprocess: null, connect() {}, disconnect() {} };
        window.__voiceProcessor = processor; return processor;
      }
    };
    window.__voiceEmit = (loud, count = 1) => {
      for (let index = 0; index < count; index++) {
        const samples = new Float32Array(1600); if (loud) samples.fill(0.1);
        window.__voiceProcessor?.onaudioprocess?.({ inputBuffer: { duration: 0.1, getChannelData: () => samples } });
      }
    };
  });
}
async function launch() {
  const env = { ...process.env, XULOOM_DATA_DIR: data, XULOOM_USER_DATA: data, XULOOM_CONFIG_DIR: config, HOME: home, USERPROFILE: home,
    XULOOM_TEST_HEADLESS: "1", NO_PROXY: "127.0.0.1,localhost", no_proxy: "127.0.0.1,localhost" };
  for (const key of ["ELECTRON_RUN_AS_NODE", "XULOOM_DEV_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "XULOOM_VOICE_BACKEND"]) delete env[key];
  app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env });
  page = await app.firstWindow(); page.setDefaultTimeout(30000); page.on("pageerror", error => errors.push(error.message));
  await page.waitForFunction(() => document.querySelector(".new-task")?.disabled === false);
  await installAudioFixture();
  await app.evaluate(({ ipcMain }) => {
    const original = ipcMain._invokeHandlers.get("workbench:invoke");
    globalThis.__voiceCalls = [];
    ipcMain.removeHandler("workbench:invoke");
    ipcMain.handle("workbench:invoke", async (event, method, params) => {
      if (method.startsWith("voice.")) globalThis.__voiceCalls.push({ method, params });
      return original(event, method, params);
    });
  });
}
const input = () => page.getByRole("textbox", { name: "任务输入", exact: true });
const calls = () => app.evaluate(() => globalThis.__voiceCalls);
async function waitForCall(method, count) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if ((await calls()).filter(row => row.method === method).length >= count) return;
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  throw new Error(`Missing ${method} call ${count}`);
}
async function startTask(value) {
  await input().fill(value); await page.getByRole("button", { name: "发送任务", exact: true }).click();
  await page.getByText("PARTIAL", { exact: true }).waitFor();
}
async function startRecording() {
  await page.getByRole("button", { name: "语音输入", exact: true }).click();
  await page.waitForFunction(() => !!window.__voiceProcessor?.onaudioprocess);
}
async function speak() {
  await page.evaluate(() => window.__voiceEmit(true, 4));
  await page.evaluate(() => window.__voiceEmit(false, 11));
}
(async () => { try {
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  fs.writeFileSync(path.join(config, "config.json"), JSON.stringify({ model_provider: "openai", openai_model: "fixture", openai_api_key: "VOICE_FIXTURE_KEY",
    openai_base_url: `http://127.0.0.1:${server.address().port}/v1` }));
  await launch(); await page.locator(".new-task").click(); await startTask("RUN_VOICE");
  await input().fill("KEEP_DRAFT"); await startRecording();
  await page.evaluate(() => window.__voiceEmit(true, 2));
  await waitForCall("voice.begin", 1);
  await speak();
  await page.getByText("VOICE_DONE", { exact: true }).waitFor();
  assert.equal(await input().inputValue(), "KEEP_DRAFT", "Voice delivery preserves an existing draft");
  assert.equal(await page.locator(".message.user").filter({ hasText: "VOICE_COMMAND" }).count(), 1);
  assert.equal(JSON.stringify(chatRequests.at(-1).messages).split("VOICE_COMMAND").length, 2, "The final voice text is delivered exactly once");
  assert.equal(audioRequests.length, 1);
  let rpc = await calls();
  assert.deepEqual(rpc.map(row => row.method), ["voice.begin", "voice.transcribe", "voice.end"]);
  assert.equal(rpc[0].params.id, rpc[1].params.id);
  assert.equal(await page.evaluate(() => window.__voiceStreams[0].stopped && window.__voiceContexts[0].closed), true);

  await page.locator(".new-task").click(); await startTask("RUN_TYPED"); await startRecording(); await speak();
  await page.waitForFunction(() => document.querySelector(".voice-status.transcribing"));
  await input().fill("TYPED_COMMAND");
  await page.getByRole("button", { name: "立即接管", exact: true }).click();
  await page.getByText("TYPED_DONE", { exact: true }).waitFor();
  assert.equal(typeof releaseDelayed, "function");
  releaseDelayed();
  await page.waitForTimeout(500);
  assert(!JSON.stringify(chatRequests).includes("LATE_VOICE"), "Typing first invalidates a late transcription");
  assert(!(await page.locator("body").innerText()).includes("LATE_VOICE"));
  rpc = await calls();
  assert.equal(rpc.filter(row => row.method === "voice.begin").length, 2);
  assert.equal(rpc.filter(row => row.method === "voice.end").length, 2);
  const second = rpc.filter(row => row.method === "voice.begin")[1];
  assert(rpc.some(row => row.method === "voice.end" && row.params.id === second.params.id), "Cancellation releases the onset gate before transcription returns");

  await startRecording(); await page.evaluate(() => window.__voiceEmit(false, 2));
  await page.getByRole("button", { name: "停止并识别语音", exact: true }).click();
  await page.getByRole("button", { name: "语音输入", exact: true }).waitFor();
  assert.equal(audioRequests.length, 2, "Silence is never sent to transcription");

  await app.evaluate(({ ipcMain }) => {
    const current = ipcMain._invokeHandlers.get("workbench:invoke"); let once = true;
    ipcMain.removeHandler("workbench:invoke");
    ipcMain.handle("workbench:invoke", async (event, method, params) => {
      if (method.startsWith("voice.")) globalThis.__voiceCalls.push({ method, params });
      if (method === "prompt" && once) { once = false; throw new Error("VOICE_SEND_FAILED"); }
      return current(event, method, params);
    });
  });
  await startRecording(); await speak(); await page.locator(".session-error").filter({ hasText: "VOICE_SEND_FAILED" }).waitFor();
  assert.equal(await input().inputValue(), "VOICE_FAILURE", "An idle send failure keeps recognized text in the draft");
  assert.equal(audioRequests.length, 3);
  // Cancellation must also work during the permission prompt and AudioContext startup.
  await page.evaluate(() => {
    const devices = navigator.mediaDevices;
    const get = devices.getUserMedia;
    devices.getUserMedia = () => new Promise(resolve => {
      window.__grantMic = async () => { devices.getUserMedia = get; resolve(await get()); };
    });
  });
  const mic = page.getByRole("button", { name: "语音输入", exact: true });
  await mic.click();
  await page.getByRole("button", { name: "停止并识别语音" }).click();
  await page.evaluate(() => window.__grantMic());
  assert(await mic.isVisible(), "Clicking stop during permission request cancels the pending start");
  assert(await page.evaluate(() => window.__voiceStreams.at(-1).stopped));
  await page.evaluate(() => {
    const resume = AudioContext.prototype.resume;
    AudioContext.prototype.resume = () => new Promise(resolve => {
      AudioContext.prototype.resume = resume;
      window.__resumeMic = resolve;
    });
  });
  await mic.click();
  await page.waitForFunction(() => !!window.__resumeMic);
  await input().fill("TYPE_WHILE_OPENING");
  assert(await page.evaluate(() => window.__voiceStreams.at(-1).stopped && window.__voiceContexts.at(-1).closed));
  await startRecording();
  await page.evaluate(() => window.__resumeMic());
  await page.evaluate(() => window.__voiceEmit(false, 2));
  await page.getByRole("button", { name: "停止并识别语音" }).click();
  await mic.waitFor();
  assert(await page.evaluate(() => window.__voiceStreams.every(s => s.stopped) && window.__voiceContexts.every(c => c.closed)));
  assert.equal(audioRequests.length, 3);
  await startRecording();
  await page.evaluate(() => {
    window.__voiceEmit(true, 5);
    window.__voiceStreams.at(-1).getTracks()[0].dispatchEvent(new Event("ended"));
  });
  await mic.waitFor({timeout:2000});
  assert(await page.evaluate(() => window.__voiceStreams.at(-1).stopped && window.__voiceContexts.at(-1).closed));
  assert.equal(audioRequests.length, 3, "Unplugging the microphone does not submit a partial command");
  assert.equal(await input().inputValue(), "TYPE_WHILE_OPENING");
  assert.equal(await page.locator(".message.user").filter({ hasText: "VOICE_FAILURE" }).count(), 0, "Rejected dispatch leaves no phantom user turn");
  await input().evaluate(async element => {
    const canvas = document.createElement("canvas");
    const blob = await new Promise(resolve => canvas.toBlob(resolve));
    const transfer = new DataTransfer();
    transfer.items.add(new File([blob], "unsent.png", {type:"image/png"}));
    element.dispatchEvent(new ClipboardEvent("paste", {clipboardData:transfer,bubbles:true,cancelable:true}));
  });
  await page.locator(".attachment-draft .attachment-chip").waitFor();
  await startRecording(); await speak();
  await page.getByText("VOICE_TEXT_ONLY", {exact:true}).waitFor();
  assert.equal(await page.locator(".attachment-draft .attachment-chip").count(),1,"Voice input cannot submit a draft attachment");
  assert.equal(await input().inputValue(),"TYPE_WHILE_OPENING");
  assert(!JSON.stringify(chatRequests.at(-1)).includes("unsent.png"));
  assert(!JSON.stringify(chatRequests.at(-1)).includes("data:image"));
  assert.deepEqual(errors, []);
  console.log("PASS: simulated microphone, local VAD onset gate, valid WAV, one-time takeover, typed-input priority, silence suppression, resource cleanup and failure draft preservation.");
} catch (error) {
  if (page) console.error((await page.locator("body").innerText().catch(() => "")).slice(-5000));
  throw error;
} finally {
  if (releaseDelayed) releaseDelayed();
  if (app) await app.close().catch(() => {});
  server.closeAllConnections(); server.close();
} })().catch(error => { console.error(error); process.exitCode = 1; });
