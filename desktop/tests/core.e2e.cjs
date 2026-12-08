// Core uses the ordinary turn path with a local fixture; Full user data stays untouched.
const { _electron: electron } = require('playwright');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), http = require('node:http'), assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..'), fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'xuloom-core-ui-'));
const data = path.join(fixture, 'data'), config = path.join(fixture, 'config'), home = path.join(fixture, 'home'), project = path.join(fixture, 'project');
for (const directory of [data, config, home, project]) fs.mkdirSync(directory);
const python = process.env.XULOOM_TEST_EXECUTABLE ? path.join(path.dirname(process.env.XULOOM_TEST_EXECUTABLE), 'resources/python/python.exe') : process.env.XULOOM_PYTHON || 'python';
fs.writeFileSync(path.join(data, 'workbench.json'), JSON.stringify({ projects: [], defaultDirectory: project, python }));
const errors = [], requests = [];
let app;
const server = http.createServer((req, res) => {
  let raw = ''; req.on('data', chunk => raw += chunk);
  req.on('end', () => {
    try {
      const body = JSON.parse(raw); requests.push(body);
      if (body.stream) {
        const names = body.tools.map(t => t.function.name);
        for (const name of ["ask_user_question_tool", "grep_tool", "glob_tool"]) assert(names.includes(name), name);
        assert(!names.includes("web_search_tool") && !names.includes("web_fetch_tool"));
      }
      if (!body.stream) return res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ choices: [{ message: { content: '[]' } }] }));
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.write('data: ' + JSON.stringify({ choices: [{ index: 0, delta: { content: 'CORE_LOCAL_RESPONSE' }, finish_reason: null }] }) + '\n\n');
      res.write('data: ' + JSON.stringify({ choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] }) + '\n\n');
      res.end('data: [DONE]\n\n');
    } catch (error) { errors.push(error.stack); res.writeHead(500).end('Owned fixture failed'); }
  });
});
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  fs.writeFileSync(path.join(config, 'config.json'), JSON.stringify({ active_model_connection: 'owned', model_provider: 'openai', model_connections: [{
    id: 'owned', name: 'Core fixture', provider: 'openai', model: 'fixture', models: ['fixture'], api_key: 'owned-key', base_url: `http://127.0.0.1:${server.address().port}/v1`,
  }] }));
  const env = { ...process.env };
  for (const key of Object.keys(env)) if (/^(XULOOM_|OPENAI_|ANTHROPIC_|GIT_CONFIG_)/.test(key) || ['ELECTRON_RUN_AS_NODE', 'PYTHONHOME', 'PYTHONPATH'].includes(key)) delete env[key];
  Object.assign(env, { XULOOM_EDITION: 'core', XULOOM_TEST_HEADLESS: '1', XULOOM_PYTHON: python, XULOOM_USER_DATA: data, XULOOM_DATA_DIR: data, XULOOM_CONFIG_DIR: config, XULOOM_SKILLS_PATHS: '', HOME: home, USERPROFILE: home, XULOOM_NETWORK_MODE: 'direct' });
  try {
    app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env });
    const page = await app.firstWindow(); page.setDefaultTimeout(45000); page.on('pageerror', error => errors.push(error.stack));
    await page.waitForFunction(() => document.querySelector('.new-task')?.disabled === false);
    assert.equal(await page.evaluate(() => window.xuloom.edition), 'core');
    assert.equal(await page.getByText('Xuloom Core', { exact: true }).count(), 1);
    assert.equal(await page.getByText('Scaling 蜂群', { exact: true }).count(), 0);
    await page.locator('.new-task').click(); await page.locator('.session-item.active').waitFor();
    const blocked = await page.evaluate(async () => {
      const result = [];
      for (const method of ['media.connections', 'scaling.config', 'remote.profiles', 'agents.pipeline', 'computerUse.get']) {
        try { await window.xuloom.invoke(method); result.push(false); } catch (error) { result.push(String(error).includes('Core')); }
      }
      return result;
    });
    assert.deepEqual(blocked, [true, true, true, true, true]);
    assert.equal(requests.length, 0, 'Opening Core must not call a model');
    await page.getByRole('button', { name: '设置与模型' }).click();
    const tabs = await page.getByRole('tab').allTextContents();
    for (const label of ['生成模型', 'SSH 远程', '维护', '运行准备']) assert(!tabs.includes(label), tabs.join(','));
    assert(tabs.includes('模型连接') && !tabs.includes('Skills') && !tabs.includes('MCP 服务'), tabs.join(','));
    await page.getByRole('button', { name: '关闭设置', exact: true }).click();
    await page.getByRole('button', { name: '扩展', exact: true }).click();
    await page.getByRole('tab', { name: 'Subagents', exact: true }).click();
    assert.equal(await page.getByText('执行位置', { exact: true }).count(), 0);
    await page.getByRole('button', { name: '关闭设置' }).click();
    await page.getByRole('textbox', { name: '任务输入' }).fill('Say hello.');
    await page.getByRole('button', { name: '发送任务', exact: true }).click();
    await page.getByText('CORE_LOCAL_RESPONSE', { exact: true }).waitFor();
    await page.waitForFunction(() => !document.querySelector('.send-button.stop'));
    const live = requests.filter(body => body.stream);
    assert.equal(live.length, 1);
    const toolNames = (live[0].tools || []).map(tool => tool.function?.name || tool.name);
    assert(toolNames.includes('tool_search_tool') && toolNames.includes('file_read_tool'), toolNames);
    // Ordinary workers remain discoverable instead of bloating every simple request.
    const catalog = await page.evaluate(() => window.xuloom.invoke('capabilities.list', { session: document.querySelector('.session-item.active').dataset.sessionId }));
    assert(catalog.agents.some(agent => agent.name === 'general-purpose'), JSON.stringify(catalog));
    assert(!toolNames.some(name => /media|scaling|ultra|pipeline/.test(name)), toolNames);
    assert.deepEqual(errors, []);
    assert.equal(await page.locator('.global-notice, .error-notice, [role="alert"]').count(), 0, await page.locator('body').innerText());
    await page.waitForFunction(() => document.body.innerText.includes('CORE_LOCAL_RESPONSE') && !document.querySelector('.send-button.stop'));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    fs.mkdirSync(path.join(root, 'test-results'), { recursive: true });
    const png = await app.evaluate(async ({ BrowserWindow }) => (await BrowserWindow.getAllWindows()[0].webContents.capturePage(undefined, { stayHidden: true, stayAwake: true })).toPNG().toString('base64'));
    fs.writeFileSync(path.join(root, 'test-results', process.env.XULOOM_TEST_EXECUTABLE ? 'core-installed.png' : 'core-source.png'), Buffer.from(png, 'base64'));
    console.log('CORE_E2E_PASS');
  } finally {
    if (app) await app.close().catch(() => {});
    server.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
