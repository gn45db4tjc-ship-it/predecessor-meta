'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawnSync}=require('node:child_process');
const fixture=require('./fixtures/held-rechecks-offline.json');
const preparation=require('../recheck_preparation.cjs');
const snapshot=()=>structuredClone(fixture);

test('a held decision stays byte-for-byte intact while one unrelated item prepares',()=>{
  const s=snapshot(),before=JSON.stringify(s),r=preparation.prepare(s);
  assert.equal(r.selected.id,'plan-mechanics:beta/support');
  assert.equal(r.mode,'offline-evidence-only');
  assert.equal(r.may_write_review_records,false);
  assert.equal(r.may_change_prs,false);
  assert.deepEqual(r.held,s.open_prs);
  assert.equal(JSON.stringify(s),before);
  assert.equal(r.base_sha,s.base_sha);assert.equal(r.reference_sha256,s.reference_sha256);
  assert.match(r.blocked[0].reason,/held PR #9001/);
});

test('overlapping hero, changed hold evidence and global work stay blocked',()=>{
  for(const item of [
    {id:'plan-mechanics:alpha/support',kind:'plan-mechanics',priority:2},
    {id:'new-hero:alpha',kind:'new-hero',priority:4},
    {id:'weekly:2026-W51',kind:'weekly',priority:6},
    {id:'mechanics-conflict:official-definition-review',kind:'mechanics-conflict',priority:3}]){
    const s=snapshot();s.queue=[item];s.open_prs[0].evidence='changed';
    const r=preparation.prepare(s);assert.equal(r.selected,null);assert.equal(r.blocked.length,1);
    assert.deepEqual(r.held,s.open_prs);
  }
});

test('incomplete scope or coverage, missing exact heads, active work and nonheld PRs stop preparation',()=>{
  for(const change of [s=>s.coverage_complete=false,s=>delete s.active_branches,s=>s.active_branches=['review/recheck-working'],
    s=>s.open_prs[0].held=false,s=>s.open_prs[0].auto_merge=true,s=>delete s.open_prs[0].head_sha,s=>s.open_prs[0].files=[],
    s=>s.open_prs[0].files.push('engine.js'),s=>s.open_prs[0].items=[],s=>s.base_sha='unknown',s=>s.queue=null,
    s=>s.open_prs.push(structuredClone(s.open_prs[0]))]){
    const s=snapshot();change(s);const r=preparation.prepare(s);
    assert.equal(r.selected,null);assert(r.stop_reason);
  }
});

test('one item at a time and unknown kinds never receive preparation permission',()=>{
  const s=snapshot();s.queue.push({id:'grade-moved:gamma/carry',kind:'grade-moved',priority:1});
  const r=preparation.prepare(s);
  assert.equal(r.selected.id,'grade-moved:gamma/carry');assert.equal(r.deferred.length,1);
  s.queue=[{id:'invented:beta',kind:'invented',priority:1}];assert.equal(preparation.prepare(s).selected,null);
});

test('the existing CLI entry point replays a saved snapshot without files or PR writes',()=>{
  const temp=fs.mkdtempSync(path.join(os.tmpdir(),'pred-held-'));
  try{
    const file=path.join(temp,'snapshot.json'),raw=JSON.stringify(snapshot());fs.writeFileSync(file,raw);
    const result=spawnSync(process.execPath,[path.resolve(__dirname,'../review_queue.cjs'),'--prepare-snapshot',file],{cwd:temp,encoding:'utf8'});
    assert.equal(result.status,0,result.stderr);
    const r=JSON.parse(result.stdout);assert.equal(r.selected.id,'plan-mechanics:beta/support');
    assert.equal(fs.readFileSync(file,'utf8'),raw);assert.deepEqual(fs.readdirSync(temp),['snapshot.json']);
    const missing=spawnSync(process.execPath,[path.resolve(__dirname,'../review_queue.cjs'),'--prepare-snapshot'],{cwd:temp,encoding:'utf8'});
    assert.notEqual(missing.status,0);assert.deepEqual(fs.readdirSync(temp),['snapshot.json']);
    assert.equal(JSON.parse(fs.readFileSync(path.resolve(__dirname,'../free_hosting.json'))).review_auto_merge,false);
  }finally{fs.rmSync(temp,{recursive:true,force:true});}
});
