'use strict';
/* Saved-snapshot planner only. No filesystem, network, Git or PR operations. */
const SHA=/^[a-f0-9]{40}$/,DIGEST=/^[a-f0-9]{64}$/;
const REVIEW_FILE=/^(?:reviewed_guidance\.json|SOURCE-MANIFEST\.json|patch-\d+\.\d+(?:\.\d+)?\.json|docs\/rechecks\/[A-Za-z0-9._-]+\.(?:json|md))$/;

function scope(id,kind){
  if(typeof id!=='string'||!id.startsWith(kind+':'))return null;
  if(['weekly','patch-change','mechanics-conflict'].includes(kind))return '*';
  const role='(?:carry|offlane|midlane|jungle|support)';
  if(['grade-moved','plan-mechanics'].includes(kind)){
    const found=id.match(new RegExp('^'+kind+':([a-z0-9-]+)/'+role+'$'));
    return found?'hero:'+found[1]:null;
  }
  if(kind==='new-hero'&&/^new-hero:[a-z0-9-]+$/.test(id))return 'hero:'+id.slice('new-hero:'.length);
  return null;
}
function overlaps(a,b){return a==='*'||b==='*'||a===b;}

function prepare(snapshot){
  const s=snapshot||{},held=Array.isArray(s.open_prs)?structuredClone(s.open_prs):[];
  const result={schema:1,mode:'offline-evidence-only',base_sha:s.base_sha||null,
    reference_sha256:s.reference_sha256||null,held,selected:null,blocked:[],deferred:[],
    may_write_review_records:false,may_change_prs:false,requires_fresh_snapshot_before_review_write:true};
  const stop=reason=>({...result,stop_reason:reason});
  if(s.schema!==1||s.coverage_complete!==true||!SHA.test(s.base_sha||'')||!DIGEST.test(s.reference_sha256||''))
    return stop('Complete saved coverage and exact base/publication identities are required.');
  if(!Array.isArray(s.queue)||!Array.isArray(s.open_prs)||!Array.isArray(s.active_branches))
    return stop('Queue, open PRs and active branch coverage must be explicit lists; unknown is not empty.');
  if(s.active_branches.length)return stop('An unfinished or active pass owns preparation; do not start competing work.');
  if(s.queue.some(i=>!i||typeof i.id!=='string')||new Set(s.queue.map(i=>i.id)).size!==s.queue.length)
    return stop('Queue item identities are incomplete or duplicated.');
  if(new Set(s.open_prs.map(pr=>pr?.number)).size!==s.open_prs.length)
    return stop('Open PR identities are duplicated; exact held heads are ambiguous.');
  const reserved=[];
  for(const pr of s.open_prs){
    if(!pr||!Number.isSafeInteger(pr.number)||pr.number<=0||!SHA.test(pr.head_sha||''))
      return stop('Every open PR needs its number and exact saved head.');
    if(pr.held!==true||pr.decision!=='DECISION NEEDED'||pr.auto_merge!==false)
      return stop('An open pass is not an explicit held decision; the existing broad stop applies.');
    if(!Array.isArray(pr.files)||!pr.files.length||pr.files.some(f=>typeof f!=='string'||!REVIEW_FILE.test(f))
       ||!Array.isArray(pr.items)||!pr.items.length)
      return stop('Held PR file/item scope is missing or extends beyond review files.');
    for(const id of pr.items){
      const kind=typeof id==='string'?id.split(':')[0]:null,target=scope(id,kind);
      if(!target)return stop('Held PR item scope is unknown; preserve the broad stop.');
      reserved.push({target,number:pr.number});
    }
  }
  const candidates=[...s.queue].sort((a,b)=>(a.priority??99)-(b.priority??99)||a.id.localeCompare(b.id));
  for(const item of candidates){
    const target=scope(item.id,item.kind);
    if(!target){result.blocked.push({id:item.id,reason:'Unknown or unbounded item scope.'});continue;}
    const conflicts=reserved.filter(r=>overlaps(r.target,target));
    if(conflicts.length){
      result.blocked.push({id:item.id,reason:'Overlaps held PR '+[...new Set(conflicts.map(r=>'#'+r.number))].join(', ')+'. Decision and head stay unchanged.'});
    }else if(result.selected){
      result.deferred.push({id:item.id,reason:'Only one item may prepare in this replay.'});
    }else result.selected=structuredClone(item);
  }
  return result;
}
module.exports={prepare};
