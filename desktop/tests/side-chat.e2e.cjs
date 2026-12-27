const { _electron: electron } = require("playwright");
const fs=require("node:fs"),path=require("node:path"),os=require("node:os"),http=require("node:http"),assert=require("node:assert/strict");
const {atomicJSON}=require("../electron/catalog.cjs");
const root=path.resolve(__dirname,".."), fixture=fs.mkdtempSync(path.join(os.tmpdir(),"xuloom-side-chat-"));
const config=path.join(fixture,"config"),data=path.join(fixture,"data"),work=path.join(fixture,"work");
for(const dir of [config,data,work])fs.mkdirSync(dir);
atomicJSON(path.join(data,"workbench.json"),{projects:[],activeConversation:null,defaultDirectory:work});
const env={...process.env,XULOOM_CONFIG_DIR:config,XULOOM_DATA_DIR:data,XULOOM_USER_DATA:data,HOME:path.join(fixture,"home"),USERPROFILE:path.join(fixture,"home"),XULOOM_TEST_HEADLESS:"1",NO_PROXY:"127.0.0.1,localhost"};
for(const key of Object.keys(env))if(/^(OPENAI_|ANTHROPIC_)/.test(key)||["ELECTRON_RUN_AS_NODE","XULOOM_DEV_URL","HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","PYTHONPATH"].includes(key))delete env[key];
let app,page,mainId,sideId,mainResponse,sideResponse,finishMain,finishSide;
const requests=[],errors=[];
const server=http.createServer((req,res)=>{
 let raw="";req.on("data",chunk=>raw+=chunk);req.on("end",()=>{
  const body=JSON.parse(raw);requests.push(body);
  const question=[...body.messages].reverse().find(m=>m.role==="user")?.content;
  const text=typeof question==="string"?question:JSON.stringify(question);
  res.writeHead(200,{"Content-Type":"text/event-stream"});
  const send=text=>res.write("data: "+JSON.stringify({choices:[{index:0,delta:{content:text},finish_reason:null}]})+"\n\n");
  const finish=()=>{if(!res.destroyed)res.end("data: "+JSON.stringify({choices:[{index:0,delta:{},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");};
  if(text.includes("MAIN_RUNNING")){mainResponse=res;finishMain=()=>{send(" MAIN_FINISHED");finish();};send("MAIN_IS_RUNNING");return;}
  if(text.includes("SIDE_HOLD")){sideResponse=res;finishSide=()=>{send(" SIDE_FINISHED");finish();};send("SIDE_IS_RUNNING");return;}
  send(text.includes("SIDE_QUESTION")?"SIDE_ANSWER":"A selected phrase for a side question. 原文不可翻译。");finish();
 });
});
async function launch(){
 app=await electron.launch({executablePath:process.env.XULOOM_TEST_EXECUTABLE,args:process.env.XULOOM_TEST_EXECUTABLE?[]:[root],env});
 page=await app.firstWindow();page.setDefaultTimeout(45000);page.on("pageerror",error=>errors.push(error.message));
 await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].webContents.setBackgroundThrottling(false));
 await page.waitForFunction(()=>!document.querySelector(".new-task")?.disabled);
}
async function sendMain(text){
 await page.getByRole("textbox",{name:"任务输入",exact:true}).fill(text);
 await page.getByRole("button",{name:"发送任务",exact:true}).click();
}
async function select(){
 await page.locator('.transcript [data-quote-source]').filter({hasText:"A selected phrase"}).last().evaluate(element=>{
  const node=element.querySelector("p").firstChild,range=document.createRange();range.setStart(node,0);range.setEnd(node,17);
  const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);
  element.dispatchEvent(new MouseEvent("mouseup",{bubbles:true,button:0}));
 });
}
(async()=>{try{
 await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
 atomicJSON(path.join(config,"config.json"),{model_provider:"openai",active_model_connection:"main",
  model_connections:[{id:"main",name:"Main",provider:"openai",model:"side-fixture",models:["side-fixture","alternate"],
   api_key:"OWNED_FIXTURE_KEY",base_url:`http://127.0.0.1:${server.address().port}/v1`},
   {id:"other",name:"Other",provider:"openai",model:"alternate",models:["alternate"],
    model_reasoning:{alternate:{adapter:"openai",efforts:["low","high"],effort:"low",thinking:"default",canDisable:false}},
    api_key:"OTHER_FIXTURE_KEY",base_url:`http://127.0.0.1:${server.address().port}/v1`}],network_mode:"direct",new_session_preferences:{permissionMode:"full",collaborationMode:"solo"}});
 await launch();await page.locator(".new-task").click();await sendMain("BASE_CONTEXT");
 await page.getByText("A selected phrase for a side question. 原文不可翻译。",{exact:true}).last().waitFor();
 await page.waitForFunction(()=>!document.querySelector(".send-button.stop"));
 // Selection adds to existing draft without a model call.
 await page.getByRole("textbox",{name:"任务输入",exact:true}).fill("Keep my question");
 await select();await page.getByRole("button",{name:"添加到对话",exact:true}).click();
 assert((await page.getByRole("textbox",{name:"任务输入",exact:true}).inputValue()).startsWith("Keep my question"));
 assert((await page.getByRole("textbox",{name:"任务输入",exact:true}).inputValue()).includes("> A selected phrase"));
 assert.equal(requests.length,1);
 await sendMain("MAIN_RUNNING");await page.getByText("MAIN_IS_RUNNING",{exact:true}).last().waitFor();
 await select();await page.getByRole("button",{name:"在侧边聊天中提问",exact:true}).click();
 const side=page.getByRole("region",{name:"侧边聊天",exact:true});await side.getByRole("textbox",{name:"侧聊输入",exact:true}).waitFor();
 const initial=await page.evaluate(()=>window.xuloom.invoke("app.initialize"));
 const parent=initial.restored.find(s=>!s.sideChat),child=initial.restored.find(s=>s.sideChat);
 // app.initialize's restoration snapshot is intentionally cached; discover identities from catalog instead.
 const ids=await page.evaluate(()=>window.xuloom.invoke("catalog.refresh"));
 const rows=[...(ids.standalone||[]),...ids.projects.flatMap(p=>p.sessions)];
 const sideRow=rows.find(r=>r.title.startsWith("侧聊："));assert(sideRow);sideId=sideRow.id;
 mainId=rows.find(r=>r.id!==sideId).id;
 assert.equal(await page.locator(".session-item").filter({hasText:"侧聊："}).count(),0,"Side chat leaked into the sidebar");
 await side.getByRole("separator").press("ArrowLeft");
 assert((await side.boundingBox()).width > 320);
 assert.equal(requests.length,2,"Opening a side chat must not call a model");
 const sideConfig=await page.evaluate(id=>window.xuloom.invoke("config.get",{session:id}),sideId);assert.equal(sideConfig.model,"side-fixture");
 const sideDraft=await side.getByRole("textbox",{name:"侧聊输入",exact:true}).inputValue();
 assert(sideDraft.includes("> A selected phrase"));
 const model=side.getByRole("combobox",{name:"选择侧聊模型",exact:true});
 const original=JSON.stringify(["main","side-fixture"]), alternate=JSON.stringify(["other","alternate"]);
 assert.equal(await model.count(),1,"Side chat needs its own model picker");
 assert.equal(await model.inputValue(),original);
 assert.equal(await model.isEnabled(),true,"Running parent must not lock the side chat");
 await model.selectOption(alternate);
 await page.waitForFunction(value=>document.querySelector(".side-chat .model-picker:enabled")?.value===value,alternate);
 await side.getByLabel("推理强度",{exact:true}).selectOption("high");
 await page.waitForFunction(()=>document.querySelector(".side-chat .reasoning-picker:enabled")?.value==="high");
 assert.equal(await side.locator("textarea").inputValue(),sideDraft);
 assert.equal(await page.getByLabel("选择模型",{exact:true}).inputValue(),original);
 assert.equal(requests.length,2);
 await page.waitForFunction(()=> {
  const controls=document.querySelector(".side-model-controls");
  return controls && controls.scrollWidth<=controls.clientWidth &&
   controls.querySelector(".model-picker").offsetTop===controls.querySelector(".reasoning-picker").offsetTop;
 });
 await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
 const preview=await app.evaluate(async({BrowserWindow})=>(await BrowserWindow.getAllWindows()[0].webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG().toString("base64"));
 fs.mkdirSync(path.join(root,"build"),{recursive:true});
 fs.writeFileSync(path.join(root,"build","side-model-"+(process.env.XULOOM_EDITION||"full")+".png"),Buffer.from(preview,"base64"));
 await side.getByRole("textbox",{name:"侧聊输入",exact:true}).fill(sideDraft+"SIDE_QUESTION");
 await side.getByRole("button",{name:"发送侧聊",exact:true}).click();await side.getByText("SIDE_ANSWER",{exact:true}).waitFor();
 assert(mainResponse&&!mainResponse.writableEnded,"The main task must continue");
 assert.equal(requests.at(-1).model,"alternate");
 assert.equal(requests.at(-1).reasoning_effort,"high");
 const inherited=JSON.stringify(requests.at(-1).messages);
 for(const text of ["BASE_CONTEXT","MAIN_RUNNING","MAIN_IS_RUNNING","reference only"])assert(inherited.includes(text),text);
 assert(!requests.at(-1).tools.some(tool=>["Agent","ManageAgent","spawn_agent","agent_tool"].includes(tool.function.name)));
 assert.equal(await side.getByText("MAIN_RUNNING",{exact:true}).count(),0);
 await page.waitForFunction(()=>!document.querySelector(".side-chat textarea")?.disabled);
 await model.selectOption(original);
 await page.waitForFunction(value=>document.querySelector(".side-chat .model-picker:enabled")?.value===value,original);
 assert.equal(await side.locator(".reasoning-picker").count(),0);
 await model.selectOption(alternate);
 await page.waitForFunction(()=>document.querySelector(".side-chat .reasoning-picker:enabled")?.value==="high");
 await side.getByRole("textbox",{name:"侧聊输入",exact:true}).fill("SIDE_HOLD");
 await side.getByRole("button",{name:"发送侧聊",exact:true}).click();await side.getByText("SIDE_IS_RUNNING",{exact:true}).waitFor();
 assert.equal(await model.isDisabled(),true);
 const switcher=side.getByRole("combobox",{name:"切换侧聊"});
 const add=side.getByRole("button",{name:"新建侧聊"});
 const tab=page.locator(".panel-tabs").getByRole("button",{name:"侧聊",exact:true});
 assert.equal(await tab.count(),1);
 await add.click();await page.waitForFunction(()=>document.querySelectorAll(".side-picker option").length===2);
 await side.locator("textarea:enabled").waitFor();
 assert.equal(await switcher.evaluate(el=>el.selectedIndex),1);
 assert.equal(await model.inputValue(),original,"New side chat must inherit the parent model");
 assert.equal(await side.locator("textarea").inputValue(),"");
 assert.equal(await side.getByText("SIDE_IS_RUNNING",{exact:true}).count(),0);
 await side.locator("textarea").fill("SECOND_DRAFT");
 await switcher.selectOption({index:0});
 await side.getByText("SIDE_IS_RUNNING",{exact:true}).waitFor();
 assert(sideResponse&&!sideResponse.writableEnded);
 await page.locator(".panel-tabs").getByRole("button",{name:"活动",exact:true}).click();
 await tab.click();await side.getByText("SIDE_IS_RUNNING",{exact:true}).waitFor();
 await side.getByRole("button",{name:"关闭侧边聊天",exact:true}).click();
 assert(sideResponse&&!sideResponse.writableEnded,"Closing the panel must not cancel its task");
 await page.getByRole("button",{name:"打开侧边聊天",exact:true}).click();await side.getByText("SIDE_IS_RUNNING",{exact:true}).waitFor();
 await side.getByRole("button",{name:"停止侧聊",exact:true}).click();await page.waitForFunction(()=>!document.querySelector(".side-chat textarea")?.disabled);
 assert(mainResponse&&!mainResponse.writableEnded,"Stopping the side chat cannot cancel main");
 finishMain();await page.waitForFunction(()=>!document.querySelector(".send-button.stop"));
 await side.getByRole("textbox",{name:"侧聊输入",exact:true}).fill("Unsaved side draft 原文");
 const sync=side.getByRole("button",{name:"同步主对话",exact:true});
 const count=requests.length;
 await sync.click();
 await side.getByRole("status").filter({hasText:"已同步"}).waitFor();
 assert.equal(requests.length,count);
 assert.equal(await side.locator("textarea").inputValue(),"Unsaved side draft 原文");
 await switcher.selectOption({index:1});
 await page.waitForFunction(()=>document.querySelector(".side-chat textarea:enabled")?.value==="SECOND_DRAFT");
 await add.click();await page.waitForFunction(()=>document.querySelectorAll(".side-picker option").length===3);
 await side.locator("textarea:enabled").waitFor();
 assert.equal(await switcher.evaluate(el=>el.selectedIndex),2);
 await side.locator("textarea").fill("THIRD_DRAFT");
 await switcher.selectOption({index:1});
 await page.waitForFunction(()=>document.querySelector(".side-chat textarea:enabled")?.value==="SECOND_DRAFT");
 assert.equal(requests.length,count);
 assert.equal(await page.locator(".session-item").filter({hasText:"侧聊："}).count(),0);
 await app.close();app=null;
 await launch();
 await page.getByRole("button",{name:"展开能力面板",exact:true}).click();
 await page.locator(".panel-tabs").getByRole("button",{name:"侧聊",exact:true}).click();
 const restored=page.locator(".side-chat");
 await restored.locator("textarea:enabled").waitFor();
 const picker=restored.getByRole("combobox",{name:"切换侧聊"});
 assert.deepEqual(await picker.locator("option").allTextContents(),["侧聊 1","侧聊 2","侧聊 3"]);
 assert.equal(await restored.locator("textarea").inputValue(),"SECOND_DRAFT");
 await picker.selectOption({index:2});
 await page.waitForFunction(()=>document.querySelector(".side-chat textarea")?.value==="THIRD_DRAFT");
 await restored.locator("textarea").fill("SIDE_QUESTION_THREE");
 await restored.getByRole("button",{name:"发送侧聊",exact:true}).click();
 await restored.getByText("SIDE_ANSWER",{exact:true}).waitFor();
 assert.equal(requests.at(-1).model,"side-fixture");
 const thirdMessages=JSON.stringify(requests.at(-1).messages);
 assert(thirdMessages.includes("MAIN_FINISHED") && !thirdMessages.includes("SIDE_HOLD"));
 await picker.selectOption({index:0});
 await page.waitForFunction(()=>document.querySelector(".side-chat textarea")?.value==="Unsaved side draft 原文");
 assert.equal(await page.getByRole("textbox",{name:"侧聊输入",exact:true}).inputValue(),"Unsaved side draft 原文");
 await page.getByRole("region",{name:"侧边聊天",exact:true}).getByText("SIDE_ANSWER",{exact:true}).waitFor();
 const reopened=page.getByRole("region",{name:"侧边聊天",exact:true});
 assert.equal(await reopened.getByLabel("选择侧聊模型",{exact:true}).inputValue(),alternate);
 assert.equal(await reopened.getByLabel("推理强度",{exact:true}).inputValue(),"high");
 await reopened.locator("textarea").fill("SIDE_QUESTION_AFTER_RESTART");
 await reopened.getByRole("button",{name:"发送侧聊",exact:true}).click();
 await reopened.getByText("SIDE_ANSWER",{exact:true}).nth(1).waitFor();
 assert.equal(requests.at(-1).model,"alternate");
 assert.equal(requests.at(-1).reasoning_effort,"high");
 assert(JSON.stringify(requests.at(-1).messages).includes("MAIN_FINISHED"));
 assert(!JSON.stringify(requests.at(-1).messages).includes("SIDE_QUESTION_THREE"));
 assert.equal(JSON.stringify(requests.at(-1).messages).split("BASE_CONTEXT").length,2);
 await reopened.locator("textarea").fill("Unsaved side draft 原文");
 await page.waitForTimeout(800);
 // English changes interface labels, preserving the quoted/user text.
 await page.evaluate(()=>localStorage.setItem("xuloom.language","en"));
 await app.close();app=null;await launch();
 await page.getByRole("button",{name:"Open side chat",exact:true}).click();
 assert.equal(await page.getByRole("textbox",{name:"Side chat input",exact:true}).inputValue(),"Unsaved side draft 原文");
 const englishSide = page.getByRole("region",{name:"Side chat",exact:true});
 await englishSide.getByText("SIDE_ANSWER",{exact:true}).nth(1).waitFor();
 await englishSide.getByRole("button",{name:"Sync main chat",exact:true}).waitFor();
 assert.equal(await englishSide.getByText("SIDE_ANSWER",{exact:true}).count(),2);
 assert(requests.some(body=>body.messages.some(m=>m.role==="user" && typeof m.content==="string" && m.content.includes("> A selected phrase") && m.content.includes("SIDE_QUESTION"))));
 assert.deepEqual(errors,[]);
 fs.mkdirSync(path.join(root,"build"),{recursive:true});
 const snapshot=await app.evaluate(async({BrowserWindow})=>{
  const image=await Promise.race([BrowserWindow.getAllWindows()[0].webContents.capturePage(undefined,{stayHidden:true,stayAwake:true}),new Promise((_,reject)=>setTimeout(()=>reject(new Error("Hidden snapshot timed out")),15000))]);
  if(image.isEmpty())throw new Error("Hidden snapshot is empty");
  return image.toPNG().toString("base64");
 });
 fs.writeFileSync(path.join(root,"build","side-chat-e2e.png"),Buffer.from(snapshot,"base64"));
 console.log("Side chat E2E passed: per-chat model and effort, panel tab, three chats, background stream, separate drafts and histories, last selection, quotes, independent stop and sync; no remote providers.");
}finally{
 finishMain?.();finishSide?.();if(app)await app.close();server.closeAllConnections?.();await new Promise(resolve=>server.close(resolve));
 fs.rmSync(fixture,{recursive:true,force:true,maxRetries:8,retryDelay:100});
}})().catch(error=>{console.error(error);process.exitCode=1;});
