/* PRED-M17: saved preview only; no owner profile, collector or external requests. */
'use strict';
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const {spawnSync}=require('node:child_process');
const root=path.resolve(__dirname,'..'),folder=path.join(root,'qa/collector-build-site');
function stageCollector(build,status,diagnosis){
  const stage=spawnSync(process.env.PYTHON_EXE||'python',['-B','tests/stage_preview.py','--output',folder,
    '--state-dir',path.join(root,'qa/collector-build-state'),'--collector',build],{cwd:root,encoding:'utf8'});
  assert.equal(stage.status,0,stage.stderr);
  const published=JSON.parse(fs.readFileSync(path.join(folder,'manifest.json'),'utf8')).local_collector;
  assert.equal(published?.build_status,status);
  assert.match(published.build_summary,diagnosis);
  assert.match(published.build_summary,/not a successful full collection/);
  return published.build_summary;
}
function serve(req,res){
  const name=new URL(req.url,'http://localhost').pathname.slice(1)||'index.html',file=path.resolve(folder,name);
  if(!file.startsWith(folder+path.sep)||!fs.existsSync(file)){res.writeHead(404).end();return;}
  const body=fs.readFileSync(file);
  res.writeHead(200,{'Content-Type':name.endsWith('.html')?'text/html':name.endsWith('.js')?'text/javascript':name.endsWith('.css')?'text/css':'application/json'}).end(body);
}
function launchBrowser(playwright,env){
  const engine=(env.BROWSER_ENGINE||'chromium').toLowerCase();
  if(engine==='webkit'||engine==='firefox') return playwright[engine].launch();
  if(engine!=='chromium'&&engine!=='edge') throw new Error('Unknown BROWSER_ENGINE: '+engine);
  if(env.BROWSER_EXECUTABLE) return playwright.chromium.launch({executablePath:env.BROWSER_EXECUTABLE});
  const channel=env.BROWSER_CHANNEL||(env.CI&&engine!=='edge'?'chrome':'msedge');
  return playwright.chromium.launch({channel});
}
module.exports={launchBrowser};

async function main(){
  const playwright=require(process.env.PLAYWRIGHT_PATH||'playwright');
  const server=http.createServer(serve);
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  let browser;
  try{
    browser=await launchBrowser(playwright,process.env);
    for(const [build,status,diagnosis] of [
      ['unknown','unknown',/build unknown/],
      ['current','matches-source',/self-reported build matches current source/],
      ['different','different-source',/differs from current source.*fixes unverified/],
    ]){
      const text=stageCollector(build,status,diagnosis);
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
    console.log('PASS unknown/current/different build visible independently of cloud freshness and full collection');
  }finally{
    await Promise.all([browser?.close(),new Promise(r=>server.close(r))]);
  }
}
if(require.main===module) main().catch(e=>{console.error(e);process.exitCode=1;});
