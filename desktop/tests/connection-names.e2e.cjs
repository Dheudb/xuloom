const { _electron: electron } = require('playwright');
const { fixtureEnv } = require('./e2e-env.cjs');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..'), fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'xuloom-connection-names-'));
const data = path.join(fixture, 'data'), config = path.join(fixture, 'config'), home = path.join(fixture, 'home');
for (const directory of [data, config, home]) fs.mkdirSync(directory);
const configFile = path.join(config, 'config.json');
fs.writeFileSync(configFile, JSON.stringify({ active_model_connection: 'existing', model_provider: 'openai', model_connections: [
  { id: 'existing', name: '原名称', provider: 'openai', model: 'fixture-model', models: ['fixture-model'],
    base_url: 'http://127.0.0.1:1/v1', api_key: 'local-fixture-key' }
] }));
const read = () => JSON.parse(fs.readFileSync(configFile, 'utf8'));
let app, page;
async function launch() {
  app = await electron.launch({ executablePath: process.env.XULOOM_TEST_EXECUTABLE,
    args: process.env.XULOOM_TEST_EXECUTABLE ? [] : [root],
    env: fixtureEnv({ data, config, home }), timeout: 30000 });
  page = await app.firstWindow(); page.setDefaultTimeout(15000);
  await page.waitForFunction(() => document.querySelector('.new-task')?.disabled === false);
}
async function open() {
  await page.getByRole('button', { name: '设置与模型', exact: true }).click();
  await page.getByLabel('API 连接', { exact: true }).waitFor();
  assert.equal(await page.locator('.model-options').evaluate(node => node.open), false);
  assert(await page.getByLabel('连接名称', { exact: true }).isVisible(), 'Naming must be available without expanding advanced settings');
  const spacing = await page.locator('.api-connection-row').evaluate(row =>
    row.nextElementSibling.getBoundingClientRect().top - row.getBoundingClientRect().bottom);
  assert(spacing >= 16 && spacing <= 20, `Connection name needs normal field spacing, got ${spacing}px`);
}
async function save() {
  await page.getByRole('button', { name: '保存配置', exact: true }).click();
  await page.getByRole('dialog', { name: '工作台设置', exact: true }).waitFor({ state: 'hidden' });
}
(async () => {
  try {
    await launch(); await open();
    await page.getByLabel('连接名称', { exact: true }).fill('重命名连接 中文');
    await save();
    assert.equal(read().model_connections[0].name, '重命名连接 中文');
    assert.equal(read().model_connections[0].id, 'existing');
    await open();
    assert.equal(await page.getByLabel('连接名称', { exact: true }).inputValue(), '重命名连接 中文');
    await page.getByLabel('连接名称', { exact: true }).fill('取消的名称');
    await page.getByRole('button', { name: '取消', exact: true }).click();
    assert.equal(read().model_connections[0].name, '重命名连接 中文');
    await open();
    await page.getByRole('button', { name: '新增 API', exact: true }).click();
    assert(await page.getByLabel('连接名称', { exact: true }).isVisible());
    await page.getByLabel('连接名称', { exact: true }).fill('新增连接');
    await page.getByLabel('API 地址', { exact: true }).fill('http://127.0.0.1:2/v1');
    await page.getByLabel('API Key', { exact: true }).fill('new-fixture-key');
    await page.getByLabel('模型 ID', { exact: true }).fill('new-fixture');
    await save();
    assert.equal(read().model_connections.length, 2);
    const added = read().model_connections.find(connection => connection.id !== 'existing');
    assert.equal(added.name, '新增连接');
    await app.close(); app = null; await launch(); await open();
    assert.equal(await page.getByLabel('连接名称', { exact: true }).inputValue(), '新增连接');
    await page.getByLabel('API 连接', { exact: true }).selectOption('existing');
    assert.equal(await page.getByLabel('连接名称', { exact: true }).inputValue(), '重命名连接 中文');
    assert.equal(read().model_connections.find(connection => connection.id === 'existing').models[0], 'fixture-model');
    console.log('CONNECTION_NAMES_PASS: visible create/rename, cancel, stable IDs, multiple connections and restart; no provider requests');
  } finally { if (app) await app.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
