const { _electron: electron } = require('playwright');
const { fixtureEnv } = require('./e2e-env.cjs');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),http=require('node:http'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..'),fixture=fs.mkdtempSync(path.join(os.tmpdir(),'xuloom-reasoning-discovery-'));
const data=path.join(fixture,'data'),config=path.join(fixture,'config'),home=path.join(fixture,'home');
for(const dir of [data,config,home])fs.mkdirSync(dir);
const rows=[
 {id:'Claude-Opus-5.5',x_features:{reasoning_efforts:['low','medium','high','xhigh','max'],reasoning_none:true}},
 {id:'Codex-GPT-6.2-Sol',x_features:{reasoning_efforts:['low','medium','high','xhigh','max']}},
 {id:'Mystical-Claude-Opus-5.5',x_features:{reasoning_efforts:['max'],reasoning_none:true}},
 {id:'Unknown-alias'}];
const calls=[];let app,page;
const server=http.createServer((req,res)=>{
 assert.equal(req.headers.authorization,'Bearer owned-fixture-key');
 if(req.method==='GET'){
  assert.equal(req.url,'/v1/models');calls.push('GET');
  res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({data:rows}));return;
 }
 let raw='';req.on('data',chunk=>raw+=chunk);req.on('end',()=>{
  const body=JSON.parse(raw);calls.push(body);
  assert.equal(body.model,'Claude-Opus-5.5');assert.equal(body.reasoning_effort,'max');
  assert(!body.thinking&&!body.output_config,'OpenAI gateway must not get native Anthropic controls');
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  res.write('data: '+JSON.stringify({choices:[{index:0,delta:{content:'REASONING_METADATA_OK'},finish_reason:null}]})+'\n\n');
  res.write('data: '+JSON.stringify({choices:[{index:0,delta:{},finish_reason:'stop'}]})+'\n\n');res.end('data: [DONE]\n\n');
 });
});
(async()=>{try{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const base=`http://127.0.0.1:${server.address().port}/v1`;
 const manual={adapter:'openai',efforts:['low'],canDisable:false,thinking:'default',effort:'low',budgetTokens:2048};
 fs.writeFileSync(path.join(config,'config.json'),JSON.stringify({active_model_connection:'gateway',model_provider:'openai',model_connections:[
  {id:'gateway',name:'Fixture gateway',provider:'openai',base_url:base,api_key:'owned-fixture-key',model:rows[0].id,models:rows.map(r=>r.id),model_reasoning:{[rows[1].id]:manual}}
 ]}));
 app=await electron.launch({executablePath:process.env.XULOOM_TEST_EXECUTABLE,args:process.env.XULOOM_TEST_EXECUTABLE?[]:[root],env:fixtureEnv({data,config,home}),timeout:30000});
 page=await app.firstWindow();page.setDefaultTimeout(20000);
 await page.waitForFunction(()=>document.querySelector('.new-task')?.disabled===false);
 await page.getByRole('button',{name:'设置与模型',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'工作台设置',exact:true});
 await dialog.locator('.model-options > summary').click();
 await dialog.getByRole('button',{name:'管理模型',exact:true}).click();
 await dialog.getByRole('button',{name:'从 API 获取模型',exact:true}).click();
 await dialog.getByRole('status').filter({hasText:/已读取/}).waitFor();
 assert.equal(await dialog.getByLabel('推理参数格式',{exact:true}).inputValue(),'openai','Discovery must fill controls without per-model setup');
 const choices=dialog.getByRole('group',{name:'已配置模型',exact:true});
 await choices.getByRole('button',{name:rows[2].id,exact:true}).click();
 assert.deepEqual(await dialog.locator('.reasoning-effort-options input:checked').evaluateAll(nodes=>nodes.map(n=>n.closest('label').textContent)),['不推理','最高']);
 await choices.getByRole('button',{name:rows[0].id,exact:true}).click();
 await dialog.getByRole('button',{name:'保存配置',exact:true}).click();await dialog.waitFor({state:'hidden'});
 const saved=JSON.parse(fs.readFileSync(path.join(config,'config.json'),'utf8')).model_connections[0];
 assert.deepEqual(saved.model_reasoning[rows[1].id],manual,'Explicit settings win over metadata');
 assert(!saved.model_reasoning[rows[3].id]);assert.equal(calls.length,1,'Discovery must not generate or probe');
 await page.locator('.new-task').click();await page.locator('.session-item.active').waitFor();
 await page.getByLabel('推理强度',{exact:true}).selectOption('max');
 await page.waitForFunction(()=>!document.querySelector('.reasoning-picker')?.disabled);
 await page.getByRole('textbox',{name:'任务输入',exact:true}).fill('LOCAL_REASONING_CHECK');
 await page.getByRole('button',{name:'发送任务',exact:true}).click();
 await page.getByText('REASONING_METADATA_OK',{exact:true}).last().waitFor();
 await page.waitForFunction(()=>!document.querySelector('.send-button.stop'));
 assert.equal(calls.filter(v=>v==='GET').length,1);
 console.log('REASONING_DISCOVERY_PASS: one catalog GET imports per-model effort levels, keeps manual overrides, and selected effort reaches local Chat wire');
}finally{if(app)await app.close();server.closeAllConnections();server.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
