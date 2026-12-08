const { _electron: electron } = require('playwright');
const { fixtureEnv } = require('./e2e-env.cjs');
const { SessionCatalog, atomicJSON } = require('../electron/catalog.cjs');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..'), fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'xuloom-settings-clarity-'));
const data = path.join(fixture, 'data'), config = path.join(fixture, 'config'), project = path.join(fixture, 'project');
for (const p of [data, config, project]) fs.mkdirSync(p);
let settings = { projects: [], layout: { sidebarWidth: 390 } };
const catalog = new SessionCatalog(() => settings, v => { settings = v; }, data);
const row = catalog.createStandalone(project);
catalog.update(row, { title: '一个应该随侧栏宽度显示更多内容的长会话标题，用来核对标题布局' });
atomicJSON(path.join(data, 'workbench.json'), settings);
atomicJSON(path.join(config, 'config.json'), { model_provider: 'openai', active_connection: 'deepseek-fixture',
  model_connections: [{ id: 'deepseek-fixture', name: 'DeepSeek fixture', provider: 'openai', model: 'deepseek-flash', models: ['deepseek-flash'], base_url: 'http://127.0.0.1:9/v1', api_key: 'fixture', native_search: { backend: 'deepseek', model: '', baseUrl: '' } }],
  web_search_default: 'jina', web_services: { jina: { api_key: 'fixture' } } });
(async () => { let app; try {
  app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE, args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root], env: fixtureEnv({ data, config, home: fixture }) });
  const page = await app.firstWindow(); page.setDefaultTimeout(30000); const errors = []; page.on('pageerror', e => errors.push(e.message));
  await page.waitForFunction(() => document.querySelector('.new-task')?.disabled === false);
  const title = page.locator('.standalone-sessions .session-select strong').first();
  assert((await title.boundingBox()).width > 220, 'Standalone titles must use the available sidebar width, not a fixed 155px');
  async function capture(name) {
    fs.mkdirSync(path.join(root, 'test-results'), { recursive: true });
    const shot = await app.evaluate(async ({ BrowserWindow }) => (await BrowserWindow.getAllWindows()[0].webContents.capturePage(undefined, { stayHidden: true, stayAwake: true })).toPNG().toString('base64'));
    fs.writeFileSync(path.join(root, 'test-results', name + '.png'), Buffer.from(shot, 'base64'));
  }
  await capture('sidebar-refined');
  await page.getByRole('button', { name: '设置与模型', exact: true }).click();
  assert.equal(await page.getByRole('tab', { name: '网页搜索', exact: true }).count(), 1, 'Search must have a dedicated settings page');
  await page.getByRole('tab', { name: '网页搜索', exact: true }).click();
  await page.locator('.search-current-route').waitFor();
  assert((await page.locator('.search-current-route').innerText()).includes('DeepSeek'));
  assert((await page.locator('.search-current-route').innerText()).includes('当前连接'));
  await page.getByLabel('通用搜索', { exact: true }).selectOption('brave');
  assert.equal(await page.getByLabel('编辑服务', { exact: true }).count(), 0, 'One service picker, not two competing dropdowns');
  assert(!(await page.getByLabel('搜索 API 地址', { exact: true }).isVisible()), 'Endpoints start collapsed');
  await page.getByLabel('搜索 API Key', { exact: true }).fill('brave-fixture');
  await page.getByRole('button', { name: '保存搜索设置', exact: true }).click();
  await page.getByRole('status').filter({ hasText: '已保存，下次搜索生效' }).waitFor();
  const saved = await page.evaluate(() => window.xuloom.invoke('config.get'));
  assert.equal(saved.nativeSearch.backend, 'deepseek', 'Saving a general provider must preserve explicit native search');
  assert.equal((await page.evaluate(() => window.xuloom.invoke('config.webSearch', {}))).selected, 'brave');
  assert((await page.locator('.search-current-route').innerText()).includes('DeepSeek'), 'Native priority stays clear after general search saves');
  await capture('search-refined');
  await app.evaluate(({ BrowserWindow }) => { const w = BrowserWindow.getAllWindows()[0]; w.setMinimumSize(600, 600); w.setSize(680, 850); });
  const fits = await page.locator('.search-settings-page').evaluate(el => { const box = el.getBoundingClientRect(); return [...el.querySelectorAll('input,select,button')].every(c => { const r = c.getBoundingClientRect(); return !r.width || r.left >= box.left - 1 && r.right <= box.right + 1; }); });
  assert(fits, 'Search controls fit at narrow widths');
  await capture('search-refined-narrow');
  await page.getByRole('button', { name: '修改连接搜索', exact: true }).click();
  assert(await page.getByLabel('联网搜索', { exact: true }).isVisible());
  assert.equal(await page.getByLabel('联网搜索', { exact: true }).inputValue(), 'deepseek');
  assert.deepEqual(errors, []);
  console.log('PASS: flexible sidebar titles; separate search page; explicit effective native route; one provider picker; general saves preserve native settings. No model calls.');
} finally { if (app) await app.close(); } })().catch(e => { console.error(e); process.exitCode = 1; });
