const { _electron: electron } = require('playwright');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), http = require('node:http'), assert = require('node:assert/strict');
const { atomicJSON } = require('../electron/catalog.cjs');
const root = path.resolve(__dirname,'..'), fixture = fs.mkdtempSync(path.join(os.tmpdir(),'xuloom-empty-recovery-'));
const data=path.join(fixture,'data'), config=path.join(fixture,'config'), home=path.join(fixture,'home');
for(const dir of [data,config,home]) fs.mkdirSync(dir);
atomicJSON(path.join(data,'workbench.json'),{projects:[]});
const python=process.env.XULOOM_PYTHON || path.join(root,'build/python/python.exe');
let app,page,calls=0,releaseAnswer; const failures=[];
const server=http.createServer((req,res)=>{let raw='';req.on('data',c=>raw+=c);req.on('end',()=>{
 try {
  const body=JSON.parse(raw);
  if(!body.stream) return res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({choices:[{message:{role:'assistant',content:'memory'}}]}));
  assert(JSON.stringify(body.messages).includes('EMPTY_RECOVERY_UI'));
  const number=++calls;
  const reply=(delta,finish)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{index:0,delta,finish_reason:null}]})+'\n\n'+'data: '+JSON.stringify({choices:[{index:0,delta:{},finish_reason:finish}]})+'\n\ndata: [DONE]\n\n');};
  if(number===1) return reply({tool_calls:[{index:0,id:'once',type:'function',function:{name:'command_tool',arguments:JSON.stringify({argv:[python,'-c',"from pathlib import Path;p=Path('once.txt');p.write_text(p.read_text()+'x' if p.exists() else 'x')"]})}}]},'tool_calls');
  if(number===2) return reply({reasoning_content:'UNFINISHED_THOUGHT_WITH_NO_VISIBLE_OUTPUT'},'stop');
  assert.equal(number,3,'Empty recovery must not repeat completed model/tool turns');
  assert(body.messages.some(m=>m.reasoning_content==='UNFINISHED_THOUGHT_WITH_NO_VISIBLE_OUTPUT'));
  releaseAnswer=()=>reply({content:'EMPTY_RECOVERY_COMPLETE'},'stop');
 }catch(error){failures.push(error.stack);res.writeHead(500).end('fixture failed');}
});});
async function launch(){
 const env={...process.env,XULOOM_DATA_DIR:data,XULOOM_USER_DATA:data,XULOOM_CONFIG_DIR:config,USERPROFILE:home,HOME:home,XULOOM_TEST_HEADLESS:'1'};
 for(const k of ['ELECTRON_RUN_AS_NODE','XULOOM_DEV_URL','OPENAI_API_KEY','OPENAI_BASE_URL','OPENAI_MODEL','XULOOM_MODEL_PROVIDER']) delete env[k];
 app=await electron.launch({args:[root],env,timeout:30000});page=await app.firstWindow();page.setDefaultTimeout(30000);page.on('pageerror',e=>failures.push(e.message));
 await page.waitForFunction(()=>document.querySelector('.new-task')?.disabled===false);
}
(async()=>{try{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 atomicJSON(path.join(config,'config.json'),{model_provider:'openai',openai_model:'fixture',openai_api_key:'fixture',openai_base_url:`http://127.0.0.1:${server.address().port}/v1`});
 await launch();await page.locator('.new-task').click();await page.locator('.session-item.active').waitFor();
 await page.getByLabel('访问权限',{exact:true}).selectOption('full');await page.waitForFunction(()=>!document.querySelector('.permission-picker').disabled);
 await page.getByRole('textbox',{name:'任务输入'}).fill('EMPTY_RECOVERY_UI');await page.getByRole('button',{name:'发送任务',exact:true}).click();
 await page.locator('.turn-retry').waitFor();assert.equal(await page.locator('.send-button.stop').count(),1);
 assert.equal(await page.locator('.turn-process[data-turn-status="completed"]').count(),0);
 assert.equal(await page.locator('.message.assistant > .markdown').count(),0,'No fabricated empty/retry answer');
 for(let i=0;i<200&&!releaseAnswer;i++) await new Promise(resolve=>setTimeout(resolve,20));
 assert(releaseAnswer);releaseAnswer();
 await page.getByText('EMPTY_RECOVERY_COMPLETE',{exact:true}).waitFor();await page.waitForFunction(()=>!document.querySelector('.send-button.stop'));
 assert.equal(calls,3);
 await page.waitForFunction(()=>document.querySelector('.turn-retry')?.dataset.retryStatus==='completed');
 assert((await page.locator('.turn-retry > summary').textContent()).includes('已重试'));

 const files=fs.readdirSync(data,{recursive:true}).filter(n=>n.endsWith('once.txt'));
 assert.equal(files.length,1);assert.equal(fs.readFileSync(path.join(data,files[0]),'utf8'),'x');
 await app.close();app=null;await launch();await page.getByText('EMPTY_RECOVERY_COMPLETE',{exact:true}).waitFor();
 assert.equal(calls,3);assert.deepEqual(failures,[]);
 console.log('PASS: reasoning-only end recovered, Retry stayed in process UI, one real side effect, final/restart preserved, no extra model polling.');
}finally{if(app)await app.close().catch(()=>{});server.closeAllConnections();server.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
