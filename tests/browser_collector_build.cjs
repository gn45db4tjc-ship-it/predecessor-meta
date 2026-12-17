/* PRED-M17: saved preview only; no owner profile, collector or external requests. */
'use strict';
const {chromium}=require(process.env.PLAYWRIGHT_PATH||'playwright');
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const {spawnSync}=require('node:child_process');
const root=path.resolve(__dirname,'..'),folder=path.join(root,'qa/collector-build-site');
const stage=spawnSync(process.env.PYTHON_EXE||'python',['-B','tests/stage_preview.py','--output',folder,
  '--state-dir',path.join(root,'qa/collector-build-state')],{cwd:root,encoding:'utf8'});
assert.equal(stage.status,0,stage.stderr);
let diagnosis='Windows collector: build unknown; source-reader fixes unverified. Check-in is not a successful full collection.';
const server=http.createServer((req,res)=>{
  const name=new URL(req.url,'http://localhost').pathname.slice(1)||'index.html',file=path.resolve(folder,name);
  if(!file.startsWith(folder+path.sep)||!fs.existsSync(file)){res.writeHead(404).end();return;}
  let body=fs.readFileSync(file);
  if(name==='manifest.json'){
    const m=JSON.parse(body);m.local_collector={checked_at:'2026-12-01T00:00:00Z',build_summary:diagnosis};
    body=Buffer.from(JSON.stringify(m));
  }
  res.writeHead(200,{'Content-Type':name.endsWith('.html')?'text/html':name.endsWith('.js')?'text/javascript':name.endsWith('.css')?'text/css':'application/json'}).end(body);
});
(async()=>{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  const browser=await chromium.launch(process.env.BROWSER_EXECUTABLE?{executablePath:process.env.BROWSER_EXECUTABLE}:
    process.env.BROWSER_CHANNEL?{channel:process.env.BROWSER_CHANNEL}:{});
  try{
    for(const text of [diagnosis,'Windows collector: matches current source-reader build (app 2.59.0, source abcdef123456). Check-in is not a successful full collection.']){
      diagnosis=text;
      const context=await browser.newContext({serviceWorkers:'block'}),page=await context.newPage();
      const origin='http://127.0.0.1:'+server.address().port;
      await page.route('**/*',route=>new URL(route.request().url()).origin===origin?route.continue():route.abort());
      await page.goto(origin);
      await page.waitForFunction(()=>document.querySelector('#freshness').textContent.includes('Windows collector:'));
      const shown=await page.locator('#freshness').textContent();
      assert(shown.includes(text),shown);
      assert(shown.includes('Your PC can be off'),shown);
      await context.close();
    }
    console.log('PASS unknown/current build visible independently of cloud freshness and full collection');
  }finally{await browser.close();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);server.close();process.exitCode=1;});
