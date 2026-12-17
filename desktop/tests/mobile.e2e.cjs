const { _electron: electron } = require("playwright");
const fs=require("node:fs"),path=require("node:path"),os=require("node:os"),http=require("node:http"),assert=require("node:assert/strict");
const {atomicJSON}=require("../electron/catalog.cjs");
const root=path.resolve(__dirname,".."), fixture=fs.mkdtempSync(path.join(os.tmpdir(),"xuloom-mobile-"));
const config=path.join(fixture,"config"),data=path.join(fixture,"data"),work=path.join(fixture,"work");
for(const dir of [config,data,work])fs.mkdirSync(dir);
atomicJSON(path.join(data,"workbench.json"),{projects:[],activeConversation:null,defaultDirectory:work});
const env={...process.env,XULOOM_CONFIG_DIR:config,XULOOM_DATA_DIR:data,XULOOM_USER_DATA:data,HOME:path.join(fixture,"home"),USERPROFILE:path.join(fixture,"home"),XULOOM_TEST_HEADLESS:"1",NO_PROXY:"127.0.0.1,localhost"};
for(const key of Object.keys(env))if(/^(OPENAI_|ANTHROPIC_)/.test(key)||["ELECTRON_RUN_AS_NODE","XULOOM_DEV_URL","HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","PYTHONPATH"].includes(key))delete env[key];
let app,page,browser,finishMain,finishSide;
const requests=[],errors=[];
const server=http.createServer((req,res)=>{
 let raw="";req.on("data",chunk=>raw+=chunk);req.on("end",()=>{
  const body=JSON.parse(raw);requests.push(body);
  const question=[...body.messages].reverse().find(m=>m.role==="user")?.content;
  const text=typeof question==="string"?question:JSON.stringify(question);
  res.writeHead(200,{"Content-Type":"text/event-stream"});
  const send=text=>res.write("data: "+JSON.stringify({choices:[{index:0,delta:{content:text},finish_reason:null}]})+"\n\n");
  const finish=()=>{if(!res.destroyed)res.end("data: "+JSON.stringify({choices:[{index:0,delta:{},finish_reason:"stop"}]})+"\n\ndata: [DONE]\n\n");};
  if(text.includes("MAIN_RUNNING")){finishMain=()=>{send(" MAIN_FINISHED");finish();};send("MAIN_IS_RUNNING");return;}
  if(text.includes("SIDE_HOLD")){finishSide=()=>{send(" SIDE_FINISHED");finish();};send("SIDE_IS_RUNNING");return;}
  if(text.includes("LONG_MOBILE_HISTORY")){send("START_OF_ANSWER " + "x".repeat(12000) + " END_OF_ANSWER");finish();return;}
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
 // Unload the old main chat, along with an existing side chat, before pairing.
 await page.getByRole("button",{name:"打开侧边聊天",exact:true}).click();
 await page.locator(".side-chat textarea:enabled").fill("HISTORY_SIDE");
 await page.locator(".side-chat textarea").press("Enter");
 await page.locator(".side-chat").getByText("HISTORY_SIDE",{exact:true}).waitFor();
 await page.locator(".side-chat textarea:enabled").waitFor();
 await page.getByRole("button",{name:"打开侧边聊天",exact:true}).click();
 const previous=await page.evaluate(async()=>(await window.xuloom.invoke("catalog.refresh")).standalone.map(s=>s.id));
 await page.locator(".new-task").click();
 await page.evaluate(async ids=>{
   for(const id of ids)await window.xuloom.invoke("session.close",{session:id});
 },previous);
 await sendMain("SHARED_SESSION");
 await page.waitForFunction(()=>!document.querySelector(".send-button.stop") && document.body.innerText.includes("SHARED_SESSION"));
 await page.getByRole("button",{name:"打开侧边聊天",exact:true}).click();
 await page.locator(".side-chat textarea:enabled").fill("PRIVATE_LOCAL_DRAFT");
 await page.getByRole("button",{name:"手机远控"}).click();
 const modal=page.locator(".mobile-link");
 assert.equal(await modal.locator('input[type="checkbox"]').count(),0);
 await modal.getByText("连接整个本地工作区").waitFor();
 fs.mkdirSync(path.join(work,"Existing"));
 await modal.locator(".mobile-custom select").selectOption("custom");
 await modal.locator('input[type="url"]').fill("https://phone.example.test");
 await modal.getByText("开启外网远控").click();
 await modal.locator("svg[role=img], svg[height='208']").last().waitFor({timeout:6000});
 const status=()=>page.evaluate(()=>window.xuloom.invoke("mobile.status"));
 const qr=(await status()).url;
 assert.match(qr,/^https:\/\/phone\.example\.test\/#[\w-]{43}$/);
 browser=await require("playwright").chromium.launch({channel:"msedge",headless:true});
 const phone=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
 phone.setDefaultTimeout(24000);
 phone.on("pageerror",err=>errors.push(err.message));
 await phone.route("**/*", async route=>{
   const req=route.request(),url=new URL(req.url());
   if(url.origin!=="https://phone.example.test") return route.abort();
   const headers={...req.headers(),host:url.host};
   try {
     const answer=await route.fetch({url:"http://127.0.0.1:18371"+url.pathname,headers,timeout:5000});
     await route.fulfill({response:answer});
   } catch { await route.abort().catch(()=>{}); }
 });
 // Simulate an embedded browser that leaves the IndexedDB open request pending.
 await phone.addInitScript(()=>{
   if(location.hash) {
     const open=indexedDB.open.bind(indexedDB);
     indexedDB.open=(...args)=>{
       const request=open(...args);
       Object.defineProperty(request,"onsuccess",{set(callback){
         request.addEventListener("success",()=>{window.finishStorage=()=>callback.call(request);});
       }});
       return request;
     };
   }
 });
 await phone.goto(qr);
 await modal.locator(".mobile-code").waitFor();
 await phone.waitForFunction(()=>document.querySelector("#digits").textContent.length===6);
 assert.equal(await phone.locator("#digits").textContent(),await modal.locator(".mobile-code").innerText());
 assert.equal(await phone.locator("main").isVisible(),false);
 assert.equal(new URL(phone.url()).hash,"");
 await modal.getByText("确认连接").click();
 await phone.locator("#log").getByText("SHARED_SESSION").waitFor();
 const drawer=async()=>{if(!await phone.locator("#drawer").isVisible())await phone.locator("#menu").click();};
 const select=async id=>{
   await drawer();
   const entry=phone.locator('#sessions [data-id="'+id+'"]').last();
   await entry.click();
 };
 await drawer();
 assert.equal(await phone.locator("#sessions [data-id]").count(),2);
 await phone.waitForFunction(()=>typeof window.finishStorage==="function");
 await phone.locator("#filter").fill("BASE_CONTEXT");
 assert.equal(await phone.locator("#sessions [data-id]").count(),1);
 await phone.locator("#filter").fill("侧聊");
 assert.equal(await phone.locator("#sessions [data-id]").count(),0);
 await phone.locator("#filter").fill("");
 await phone.evaluate(()=>window.finishStorage());
 const activeChat=await phone.locator("#sessions .active").getAttribute("data-id");
 const historyMain=await phone.locator("#sessions [data-id]").evaluateAll((options,previous)=>
   options.find(o=>previous.includes(o.dataset.id)).dataset.id,previous);
 await phone.locator("#drawer .close").click();
 await phone.locator("#sideToggle").click();
 await phone.getByText("请先处理电脑草稿或排队消息").waitFor();
 assert(!await phone.locator("body").innerText().then(text=>text.includes("PRIVATE_LOCAL_DRAFT")));
 assert(await phone.locator("#send").isDisabled());
 assert(await phone.locator("#log").getByText("SHARED_SESSION").isVisible());
 await phone.locator("#sideClose").click();
 await select(historyMain);
 await phone.locator("#log").getByText("BASE_CONTEXT",{exact:true}).waitFor();
 await phone.locator("#sideToggle").click();
 await phone.locator("#sideLog").getByText("HISTORY_SIDE",{exact:true}).waitFor();
 assert(await phone.locator("#log").getByText("BASE_CONTEXT",{exact:true}).isVisible());
 assert(await page.locator(".transcript").getByText("SHARED_SESSION",{exact:true}).isVisible());
 await select(activeChat);
 await phone.locator("#log").getByText("SHARED_SESSION").waitFor();
 assert(!/BASE_CONTEXT|FIXTURE_KEY/.test(await phone.locator("#log").innerText()));
 await page.getByText("手机已连接",{exact:true}).waitFor();
 // Hidden Electron windows do not reliably run the animation frames needed by locator.screenshot().
 const screenshot=await app.evaluate(async({BrowserWindow})=>{
   const contents=BrowserWindow.getAllWindows()[0].webContents;
   return (await contents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG().toString("base64");
 });
 fs.mkdirSync(path.join(root,"build"),{recursive:true});
 fs.writeFileSync(path.join(root,"build","mobile-dialog.png"),Buffer.from(screenshot,"base64"));
 await modal.locator("header button").click();
 await phone.reload();
 await phone.locator("#log").getByText("SHARED_SESSION").waitFor();
 await phone.screenshot({path:path.join(root,"build","mobile-screen.png")});
 await phone.locator("#models").selectOption(JSON.stringify(["other","alternate"]));
 await page.waitForFunction(()=>document.querySelector(".model-picker")?.value.includes("alternate"));
 await phone.locator("#effort:enabled").selectOption("high");
 await phone.waitForFunction(()=>document.querySelector("#effort").value==="high" && !document.querySelector("#effort").disabled);
 await phone.locator("#text").fill("MAIN_RUNNING");
 await phone.locator("#send").click();
 await phone.getByText("MAIN_IS_RUNNING",{exact:true}).waitFor();
 assert.equal(requests.filter(q=>JSON.stringify(q).includes("MAIN_RUNNING")).length,1);
 await phone.locator("#sideToggle").click();
 await phone.getByText("请先处理电脑草稿或排队消息").waitFor();
 assert(await phone.locator("#log").getByText("MAIN_IS_RUNNING",{exact:true}).isVisible());
 assert(await phone.locator("#stop").isHidden());
 assert(await phone.locator("#takeover").isHidden());
 await phone.locator("#sideClose").click();
 await phone.locator("#takeover").waitFor();
 await phone.locator("#text").fill("MOBILE_TAKEOVER");
 await phone.locator("#takeover").click();
 await phone.getByText("MOBILE_TAKEOVER",{exact:true}).waitFor();
 await phone.locator("#stop").waitFor({state:"hidden"});
 await phone.locator("#text").fill("SIDE_HOLD");
 await phone.locator("#send").click();
 await phone.getByText("SIDE_IS_RUNNING",{exact:true}).waitFor();
 await phone.locator("#stop").click();
 await phone.locator("#stop").waitFor({state:"hidden"});
 await phone.getByText("已停止",{exact:true}).waitFor();
 assert(await phone.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 await drawer();
 await phone.locator("#project").click();
 await phone.locator("#folders").getByText("Existing").click();
 await phone.locator("#body .primary:enabled").waitFor();
 assert(!await phone.locator("#body input[type=checkbox]").isChecked());
 await phone.getByPlaceholder("项目名称").fill("Mobile project");
 await phone.locator("#body .primary").click();
 await phone.locator("#group").getByText("Mobile project").waitFor();
 await phone.locator("#text").fill("MOBILE_PROJECT_MESSAGE");
 await phone.locator("#send").click();
 await phone.locator("#log .assistant").waitFor();
 await phone.locator("#more").click();
 await phone.getByText("重命名",{exact:true}).click();
 await phone.getByPlaceholder("对话名称").fill("Project main");
 await phone.getByText("保存",{exact:true}).click();
 await phone.locator("#title").getByText("Project main").waitFor();
 await phone.locator("#more").click();
 await phone.getByText("置顶对话",{exact:true}).click();
 await phone.locator("#sheet").waitFor({state:"hidden"});
 await phone.locator("#sessions").getByText("已置顶",{exact:true}).waitFor({state:"attached"});
 const parentModel=await phone.locator("#models").inputValue();
 await phone.locator("#text").fill("MAIN_DRAFT");
 await phone.locator("#sideToggle").click();
 await phone.locator("#sidePane").waitFor();
 assert.equal(await phone.locator("#title").textContent(),"Project main");
 assert.equal(await phone.locator("#group").textContent(),"Mobile project");
 await phone.locator("#sideSync:enabled").click();
 await phone.getByText("已同步主对话。",{exact:true}).waitFor();
 await phone.locator("#snapshot").getByText("主对话快照").waitFor();
 const sideModel=await phone.locator("#models option").evaluateAll((options,base)=>options.find(o=>o.value!==base).value,parentModel);
 await phone.locator("#models:enabled").selectOption(sideModel);
 await phone.locator("#text").fill("SIDE_QUESTION");
 await phone.locator("#send").click();
 await phone.locator("#sideLog").getByText("SIDE_ANSWER").waitFor();
 assert(!await phone.locator("#log").innerText().then(text=>text.includes("SIDE_ANSWER")));
 assert(await phone.locator("#log").getByText("MOBILE_PROJECT_MESSAGE").isVisible());
 await phone.locator("#stop").waitFor({state:"hidden"});
 await phone.locator("#text").fill("SIDE_DRAFT");
 const firstSide=await phone.locator("#sidePicker").inputValue();
 await phone.locator("#text").blur();
 await phone.screenshot({path:path.join(root,"build","mobile-side.png")});
 await phone.locator("#sideNew").click();
 await phone.waitForFunction(()=>document.querySelector("#sidePicker").options.length===2 && document.querySelector("#sidePicker").selectedIndex===1);
 await phone.locator("#sideLog .welcome").waitFor();
 assert.equal(await phone.locator("#text").inputValue(),"");
 await phone.locator("#sidePicker").selectOption(firstSide);
 await phone.locator("#sideLog").getByText("SIDE_ANSWER").waitFor();
 assert.equal(await phone.locator("#text").inputValue(),"SIDE_DRAFT");
 assert.equal(await phone.locator("#models").inputValue(),sideModel);
 await phone.locator("#sideClose").click();
 assert.equal(await phone.locator("#text").inputValue(),"MAIN_DRAFT");
 assert.equal(await phone.locator("#models").inputValue(),parentModel);
 await phone.locator("#sideToggle").click();
 await phone.locator("#sideLog").getByText("SIDE_ANSWER").waitFor();
 await phone.locator("#sideClose").click();
 await drawer();
 assert.equal(await phone.locator("#sessions [data-id]").count(),4); // pinned, project, two standalone
 assert(!await phone.locator("#sessions").innerText().then(text=>text.includes("侧聊")));
 await phone.screenshot({path:path.join(root,"build","mobile-drawer.png")});
 await phone.getByRole("button",{name:"在 Mobile project 新建对话"}).click();
 await phone.locator("#group").getByText("Mobile project",{exact:true}).waitFor();
 await phone.locator("#log .welcome").waitFor();
 await phone.locator("#text").fill("LONG_MOBILE_HISTORY");
 await phone.locator("#send").click();
 await phone.locator("#log").getByText("END_OF_ANSWER",{exact:false}).waitFor();
 await phone.getByText("查看更早的消息",{exact:true}).click();
 await phone.locator("#body").getByText("START_OF_ANSWER",{exact:false}).waitFor();
 await phone.locator("#sheet .close").click();
 await phone.locator("#compose").click();
 await phone.locator("#sheet").getByText("独立对话").click();
 await phone.locator("#group").getByText("独立对话",{exact:true}).waitFor();
 await phone.locator("#text").waitFor();
 await phone.locator("#compose").click();
 await phone.locator("#sheet").getByText("创建项目").click();
 await phone.locator("#body .primary:enabled").waitFor();
 await phone.getByPlaceholder("项目名称").fill("New folder");
 await phone.screenshot({path:path.join(root,"build","mobile-project.png")});
 await phone.locator("#body .primary").click();
 await phone.locator("#group").getByText("New folder").waitFor();
 assert(fs.statSync(path.join(work,"New folder")).isDirectory());
 const snapshot=await page.evaluate(()=>window.xuloom.invoke("catalog.refresh"));
 assert.equal(snapshot.projects.find(p=>p.name==="Mobile project").sessions.length,4);
 assert.equal(snapshot.standalone.length,5);
 assert(await page.locator(".transcript").getByText("SHARED_SESSION",{exact:true}).isVisible());
 await page.getByRole("button",{name:/手机远控/}).click();
 await modal.getByText("关闭远控").click();
 assert.equal((await status()).phase,"off");
 assert.equal(await page.locator(".side-chat textarea").inputValue(),"PRIVATE_LOCAL_DRAFT");
 assert.deepEqual(errors,[]);
 console.log("Mobile passed: pairing, consent, cold history, stalled storage, scope, reload, model, streaming, takeover, stop, workspace navigation, reasoning, project creation, new main/side/standalone, rename, pin, side panel, context sync, independent drafts/models, revocation.");
}finally{
 if(browser)await browser.close();
 finishMain?.();finishSide?.();if(app)await app.close();server.closeAllConnections?.();await new Promise(resolve=>server.close(resolve));
 fs.rmSync(fixture,{recursive:true,force:true,maxRetries:8,retryDelay:100});
}})().catch(error=>{console.error(error);process.exitCode=1;});
