const { _electron: electron } = require('playwright');
const { fixtureEnv } = require('./e2e-env.cjs');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..'), fixture=fs.mkdtempSync(path.join(os.tmpdir(),'xuloom-media-preferences-'));
const data=path.join(fixture,'data'), config=path.join(fixture,'config'), home=path.join(fixture,'home');
for(const dir of [data,config,home])fs.mkdirSync(dir);
fs.writeFileSync(path.join(config,'config.json'),JSON.stringify({model_connections:[],media_connections:[]}));
let app,page;const errors=[];
async function launch(){
 app=await electron.launch({executablePath:process.env.XULOOM_TEST_EXECUTABLE,args:process.env.XULOOM_TEST_EXECUTABLE?[]:[root],env:fixtureEnv({data,config,home}),timeout:30000});
 page=await app.firstWindow();page.setDefaultTimeout(15000);page.on('pageerror',e=>errors.push(e.message));
 await page.waitForFunction(()=>document.querySelector('.new-task')?.disabled===false);
}
async function open(){
 await page.getByRole('button',{name:'扩展',exact:true}).click();
 await page.getByRole('tab',{name:'生成模型',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('.media-settings')?.getAttribute('aria-busy')==='false');
}
async function configView(){return page.evaluate(()=>window.xuloom.invoke('media.models'));}
async function nameLayout(){
 const rows=await page.locator('.media-api-name').evaluateAll(nodes=>nodes.map(row=>{
  const input=row.querySelector('input').getBoundingClientRect(),button=row.querySelector('button').getBoundingClientRect();
  return {inputTop:input.top,inputBottom:input.bottom,buttonTop:button.top,buttonBottom:button.bottom};
 }));
 assert(rows.length>0);
 for(const row of rows){
  assert(Math.abs(row.inputTop-row.buttonTop)<=1,`Media name input/button tops differ: ${JSON.stringify(row)}`);
  assert(Math.abs(row.inputBottom-row.buttonBottom)<=1,`Media name input/button bottoms differ: ${JSON.stringify(row)}`);
 }
}
async function add(name,kind='图片',model='same-model',existing){
 await page.getByRole('button',{name:'添加'+(kind==='图片编辑'?'图片':kind)+'模型',exact:true}).click();
 const form=page.locator('.generation-model-form');
 await form.waitFor();
 await page.waitForFunction(()=>{
  const form=document.querySelector('.generation-model-form'),field=form?.querySelector('input,select'),panel=document.querySelector('.settings-content');
  if(!field||!panel)return false;
  const r=field.getBoundingClientRect(),p=panel.getBoundingClientRect();
  return r.top>=p.top&&r.bottom<=p.bottom&&form.contains(document.activeElement);
 },null,{timeout:3000});
 if(kind==='图片编辑') await form.getByLabel('图片用途',{exact:true}).selectOption('image-edit');
 if(existing) await form.getByLabel('选择媒体 API',{exact:true}).selectOption(existing);
 else{
  await form.getByLabel('媒体 API 名称',{exact:true}).fill(name);
  await form.getByLabel('生成模型 API 地址',{exact:true}).fill('http://127.0.0.1:1/v1');
  await form.getByLabel('生成模型 API Key',{exact:true}).fill('owned-fixture-key');
 }
 await form.getByLabel('生成模型名称',{exact:true}).fill(model);
 await form.getByRole('button',{name:'保存模型',exact:true}).click();await form.waitFor({state:'hidden'});
}
(async()=>{try{
 await launch();
 await page.getByRole('button',{name:'设置与模型',exact:true}).click();
 assert.equal(await page.getByRole('tab',{name:'生成模型',exact:true}).count(),0,'Media management belongs to Extensions');
 await page.getByRole('button',{name:'关闭设置',exact:true}).click();await open();
 await add('供应商甲');await add('供应商乙');
 const originalSize=await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].getSize());
 for(const size of [originalSize,[850,700]]){
  await app.evaluate(({BrowserWindow},value)=>BrowserWindow.getAllWindows()[0].setSize(...value),size);
  await nameLayout();
 }
 await app.evaluate(({BrowserWindow},value)=>BrowserWindow.getAllWindows()[0].setSize(...value),originalSize);
 let view=await configView();assert.equal(view.models.length,2);
 const first=view.models.find(m=>m.connectionName==='供应商甲'),second=view.models.find(m=>m.connectionName==='供应商乙');
 assert.notEqual(first.connectionId,second.connectionId);
 const picker=page.getByLabel('默认图片模型',{exact:true});
 assert((await picker.locator('option').allTextContents()).some(text=>text.includes('供应商甲 · same-model')));
 assert((await picker.locator('option').allTextContents()).some(text=>text.includes('供应商乙 · same-model')));
 await picker.selectOption(JSON.stringify([second.connectionId,second.id]));
 await page.getByRole('status').filter({hasText:'默认模型已保存。'}).waitFor();
 const row=page.locator(`[data-connection-id="${second.connectionId}"]`);
 await row.getByLabel('媒体 API 名称',{exact:true}).fill('供应商乙改名');await nameLayout();await row.getByRole('button',{name:'保存名称',exact:true}).click();
 await page.getByRole('status').filter({hasText:'连接名称已保存。'}).waitFor();
 assert((await picker.locator('option:checked').innerText()).includes('供应商乙改名'));
 for(const [kind,label] of [['video','视频'],['speech','语音'],['sound','音效'],['music','音乐']]){
  await add('',label,'same-model',first.connectionId);
  view=await configView();const target=view.models.find(m=>m.kind===kind);
  await page.getByLabel('默认'+label+'模型',{exact:true}).selectOption(JSON.stringify([target.connectionId,target.id]));
  await page.getByRole('status').filter({hasText:'默认模型已保存。'}).waitFor();
 }
 // Image-edit is an existing distinct kind, grouped under images in the UI.
 await add('', '图片编辑', 'edit-fixture', first.connectionId);
 await page.getByRole('button',{name:'关闭设置',exact:true}).click();await open();
 view=await configView();const edit=view.models.find(m=>m.kind==='image-edit');
 await page.getByLabel('默认图片编辑模型',{exact:true}).selectOption(JSON.stringify([edit.connectionId,edit.id]));
 await page.getByRole('status').filter({hasText:'默认模型已保存。'}).waitFor();
 await app.close();app=null;await launch();await open();
 view=await configView();assert.equal(Object.keys(view.defaults).length,6);
 assert.equal(view.defaults.image.connectionId,second.connectionId);
 assert.equal(view.models.find(m=>m.id===second.id).connectionName,'供应商乙改名');
 assert.equal(view.models.length,7);assert(!JSON.stringify(view).includes('owned-fixture-key'));
 await page.getByLabel('默认图片模型',{exact:true}).selectOption('');
 await page.getByRole('status').filter({hasText:'默认模型已保存。'}).waitFor();
 assert(!(await configView()).defaults.image);
 assert.deepEqual(errors,[]);
 console.log('MEDIA_PREFERENCES_PASS: Extensions only, named multiple APIs, same-model distinction, six defaults, saved key reuse, rename/restart and clear; no generation');
}catch(error){console.error('MEDIA_UI_ERRORS',errors);console.error('MEDIA_UI_STATE',await page.locator('body').innerText());throw error;}finally{if(app)await app.close();}})().catch(error=>{console.error(error);process.exitCode=1;});
