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
 // Keep a second loaded session unshared.
 await page.locator(".new-task").click();
 await sendMain("SHARED_SESSION");
 await page.waitForFunction(()=>!document.querySelector(".send-button.stop") && document.body.innerText.includes("SHARED_SESSION"));
 await page.getByRole("button",{name:"打开侧边聊天",exact:true}).click();
 await page.locator(".side-chat textarea:enabled").fill("PRIVATE_LOCAL_DRAFT");
 await page.getByRole("button",{name:"手机远控"}).click();
 const modal=page.locator(".mobile-link");
 assert.equal(await modal.locator(".mobile-list input:checked").count(),1);
 await modal.locator(".mobile-list label").filter({hasText:"侧聊"}).locator("input").check();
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
 await phone.goto(qr);
 await modal.locator(".mobile-code").waitFor();
 await phone.waitForFunction(()=>document.querySelector("#digits").textContent.length===6);
 assert.equal(await phone.locator("#digits").textContent(),await modal.locator(".mobile-code").innerText());
 assert.equal(await phone.locator("main").isVisible(),false);
 assert.equal(new URL(phone.url()).hash,"");
 await modal.getByText("确认连接").click();
 await phone.locator("#log").getByText("SHARED_SESSION").waitFor();
 assert.equal(await phone.locator("#sessions option").count(),2);
 await phone.locator("#sessions").selectOption({index:1});
 await phone.getByText("请先处理电脑草稿或排队消息").waitFor();
 assert(!await phone.locator("body").innerText().then(text=>text.includes("PRIVATE_LOCAL_DRAFT")));
 assert(await phone.locator("#send").isDisabled());
 await phone.locator("#sessions").selectOption({index:0});
 await phone.locator("#log").getByText("SHARED_SESSION").waitFor();
 assert(!/BASE_CONTEXT|FIXTURE_KEY/.test(await phone.locator("body").innerText()));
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
 await phone.locator("#text").fill("MAIN_RUNNING");
 await phone.locator("#send").click();
 await phone.getByText("MAIN_IS_RUNNING",{exact:true}).waitFor();
 assert.equal(requests.filter(q=>JSON.stringify(q).includes("MAIN_RUNNING")).length,1);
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
 await page.getByRole("button",{name:/手机远控/}).click();
 await modal.getByText("关闭远控").click();
 assert.equal((await status()).phase,"off");
 assert.equal(await page.locator(".side-chat textarea").inputValue(),"PRIVATE_LOCAL_DRAFT");
 assert.deepEqual(errors,[]);
 console.log("Mobile passed: pairing, consent, scoped transcript, reload, model, streaming, takeover, stop, revocation.");
}finally{
 if(browser)await browser.close();
 finishMain?.();finishSide?.();if(app)await app.close();server.closeAllConnections?.();await new Promise(resolve=>server.close(resolve));
 fs.rmSync(fixture,{recursive:true,force:true,maxRetries:8,retryDelay:100});
}})().catch(error=>{console.error(error);process.exitCode=1;});
