const { _electron: electron } = require("playwright");
const { fixtureEnv } = require("./e2e-env.cjs");
const fs = require("node:fs"), path = require("node:path"), os = require("node:os"), assert = require("node:assert/strict");
const { atomicJSON } = require("../electron/catalog.cjs");

async function main() {
  const root = path.resolve(__dirname, "..");
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), "xuloom-pilot-"));
  const data = path.join(fixture, "data"), config = path.join(fixture, "config"), project = path.join(fixture, "project");
  for (const dir of [data, config, project]) fs.mkdirSync(dir);
  atomicJSON(path.join(data, "workbench.json"), { projects: [], activeConversation: null, defaultDirectory: project });
  atomicJSON(path.join(config, "config.json"), { model_provider: "openai", openai_model: "fixture", openai_api_key: "fixture", openai_base_url: "http://127.0.0.1:9/v1" });
  const env = fixtureEnv({ data, config, home: path.join(fixture, "home") });
  const app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env });
  try {
    const page = await app.firstWindow();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.locator(".new-task").click();
    const input = page.getByRole("textbox", { name: "任务输入" });
    const button = page.locator(".pilot-toggle");
    await input.fill("review only");
    await button.click();
    const copy = page.getByText("复制文本草稿到助手，确认后运行");
    await copy.click();
    await page.locator(".pilot-popover").waitFor({ state: "hidden" });
    assert.equal(await input.inputValue(), "review only");
    assert.equal(await page.locator(".message.user").count(), 0);
    assert(fs.existsSync(path.join(data, "desktop-pilot")));
    await input.fill("second draft");
    await button.click();
    await copy.click();
    await page.locator(".pilot-popover [role=alert]").filter({ hasText: "已有草稿" }).waitFor();
    await page.getByText("停止并退出桌面助手").click();
    await button.click();
    await page.getByText("停止并退出桌面助手").waitFor({ state: "hidden" });
    assert.deepEqual(errors, []);
    console.log("AnyDive session, hidden desktop runtime, draft protection and shutdown passed");
  } finally { await app.close(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
