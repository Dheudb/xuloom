const { _electron: electron } = require('playwright');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os');
const http = require('node:http'), assert = require('node:assert/strict');
const { atomicJSON } = require('../electron/catalog.cjs');
const { fixtureEnv } = require('./e2e-env.cjs');
const root = path.resolve(__dirname, '..'), fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'xuloom-long-task-'));
const data = path.join(fixture, 'data'), config = path.join(fixture, 'config'), home = path.join(fixture, 'home');
for (const folder of [data, config, home]) fs.mkdirSync(folder);
atomicJSON(path.join(data, 'workbench.json'), { projects: [] });
const python = process.env.XULOOM_PYTHON || path.join(root, 'build/python/python.exe');
const calls = {}, failures = [];
const outputGate = path.join(fixture, 'emit-second');
let app, page, activeTask;
const server = http.createServer((req, res) => {
  let raw = ''; req.on('data', part => raw += part);
  req.on('end', () => {
    try {
      assert.equal(req.headers.authorization, 'Bearer fixture');
      const body = JSON.parse(raw);
      if (!body.stream) return res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: 'Local summary' } }] }));
      const task = activeTask;
      assert(JSON.stringify(body.messages).includes(task), 'Current task missing from native request');
      assert(task, 'Unexpected model request'); calls[task] = (calls[task] || 0) + 1;
      let delta, finish;
      if (calls[task] === 1) {
        const program = task.includes('QUIET') ? "print('READY',flush=True)\nwhile True: pass"
          : task.includes('EMITS') ? `import time\nfrom pathlib import Path\nprint('FIRST',flush=True)\nwhile not Path(${JSON.stringify(outputGate)}).exists(): time.sleep(.05)\nprint('SECOND',flush=True)\ntime.sleep(30)`
          : "print('DONE',flush=True)";
        delta = { tool_calls: [{ index: 0, id: 'command-' + task, type: 'function', function: { name: 'command_tool', arguments: JSON.stringify({ argv: [python, '-u', '-c', program], wait_ms: task.includes('FINISH') ? 5000 : 10000 }) } }] };
        finish = 'tool_calls';
      } else {
        assert(task.includes('FINISH'), 'Waiting or activity display spent another model request');
        delta = { content: 'COMMAND_FINISH_PASS' }; finish = 'stop';
      }
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.end('data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: null }] }) + '\n\ndata: ' + JSON.stringify({ choices: [{ index: 0, delta: {}, finish_reason: finish }] }) + '\n\ndata: [DONE]\n\n');
    } catch (error) { failures.push(error.stack); console.error(error.stack); res.writeHead(500).end('Local fixture failed'); }
  });
});
async function submit(text) {
  activeTask = text;
  await page.getByRole('textbox', { name: '任务输入' }).fill(text);
  await page.getByRole('button', { name: '发送任务', exact: true }).click();
}
async function stop() {
  await page.locator('.send-button.stop').click();
  await page.waitForFunction(() => !document.querySelector('.send-button.stop'));
  await page.waitForFunction(() => !document.querySelector('.command-activity'));
}
async function newSession() {
  await page.locator('.new-task').click();
  await page.waitForFunction(() => document.querySelector('.new-task')?.disabled === false);
  await page.getByLabel('访问权限', { exact: true }).selectOption('full');
  await page.waitForFunction(() => !document.querySelector('.permission-picker').disabled);
}
(async () => {
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    atomicJSON(path.join(config, 'config.json'), { model_provider: 'openai', openai_model: 'fixture', openai_api_key: 'fixture', openai_base_url: `http://127.0.0.1:${server.address().port}/v1` });
    app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env: fixtureEnv({ data, config, home }), timeout: 30000 });
    page = await app.firstWindow(); page.setDefaultTimeout(45000); page.on('pageerror', error => failures.push(error.message));
    await page.waitForFunction(() => document.querySelector('.new-task')?.disabled === false);
    await newSession();
    await submit('COMMAND_QUIET_75');
    const activity = page.locator('[data-command-output-age]');
    await activity.waitFor();
    await page.waitForFunction(() => /0:0[1-9] 无新输出/.test(document.querySelector('[data-command-output-age]')?.textContent || ''));
    assert((await page.getByRole('button', { name: '查看命令活动' }).getAttribute('title')).includes('不能据此判定'));
    await page.screenshot({ path: path.join(root, 'build/long-task-quiet.png') });
    await stop(); assert.equal(calls.COMMAND_QUIET_75, 1); console.log('Quiet command observed and cancelled.');
    await newSession();
    await submit('COMMAND_EMITS_76'); await activity.waitFor();
    await page.waitForFunction(() => /0:0[12] 无新输出/.test(document.querySelector('[data-command-output-age]')?.textContent || ''));
    fs.writeFileSync(outputGate, 'continue');
    await page.waitForFunction(() => /0:00 无新输出/.test(document.querySelector('[data-command-output-age]')?.textContent || ''));
    await stop(); assert.equal(calls.COMMAND_EMITS_76, 1); console.log('Fresh output reset the quiet counter; command cancelled.');
    await newSession();
    await submit('COMMAND_FINISH_77');
    await page.getByText('COMMAND_FINISH_PASS', { exact: true }).waitFor();
    assert.equal(await page.locator('.command-activity').count(), 0);
    assert.equal(calls.COMMAND_FINISH_77, 2);
    assert.deepEqual(failures, []);
    console.log('Long-task E2E passed: real quiet/busy/outputting commands, live output age, cancellation, no polling model calls.');
  } catch (error) {
    if (page && !page.isClosed()) await page.screenshot({ path: path.join(root, 'build/long-task-error.png') }).catch(() => {});
    throw error;
  } finally {
    if (app) await app.close().catch(() => {});
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    fs.rmSync(fixture, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
