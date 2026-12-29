'use strict';
// PR 288, done-when 2: the engine itself turns Faith Carry's plan on for each rank whose 27 Dec 2026 collection lists her, and
// keeps it off on Paragon+. The source text is each rank's own; the plan and its pinned text come from the shipped packet.
const test=require('node:test'),assert=require('node:assert/strict'),Meta=require('../engine.js');
const packet=require('../reviewed_guidance.json'),source=require('./fixtures/faith-carry-source-text-2026-12-27.json');
const review=packet.guidance.build_patch_review,plan=packet.guidance.builds.find(r=>r.slug==='faith'&&r.role==='carry');
function bundle(text,listed=true){
 return {patch:source.patch,official:{status:'verified',live:{version:review.patch},
   articles:Object.entries(review.article_fingerprints).map(([version,fingerprint])=>({version,fingerprint,status:'live'}))},
  guidance:structuredClone(packet.guidance),
  heroes:listed?{faith:{slug:'faith',display_name:'Faith',roles_order:['carry'],roles:{carry:{status:'unavailable'}},abilities:Object.entries(text.abilities).map(([key,t])=>({key,text:t}))}}:{},
  items:Object.fromEntries(Object.entries(text.items).map(([name,r])=>[name,{name,...structuredClone(r)}])),
  perks:Object.fromEntries(Object.entries(text.perks).map(([name,description])=>[name,{display_name:name,description}]))};
}
test('the test bundle meets the build pass, so an inactive plan below is about its text',()=>{
 assert.equal(plan.patch,review.patch);assert.equal(plan.experimental_role,true);
});
for(const [rank,row] of Object.entries(source.ranks))test('Faith Carry is active on '+rank+'+ and not on one changed word',()=>{
 const text=source.texts[row.text],engine=Meta.create(bundle(text)),r=engine.buildReview('faith','carry');
 assert.deepEqual([r.active,r.status,r.changed,r.missing],[true,'reviewed',[],[]]);
 const planned=engine.plannedBuild('faith','carry');
 assert.equal(planned.kind,'reviewed');assert.deepEqual(planned.items,[...plan.core,...plan.finish]);
 for(const [kind,name,field] of [['abilities','Q'],['items',plan.core[0],'stats'],['perks',Object.keys(text.perks)[0]]]){
  const edited=structuredClone(text);
  if(field)edited[kind][name][field]={changed:1};else edited[kind][name]+=' changed';
  assert.equal(Meta.create(bundle(edited)).buildReview('faith','carry').active,false,kind);
 }
});
test('Faith Carry is off on Paragon+, whose collection has no Faith and other item text',()=>{
 const own=source.paragon,named=source.texts[0];
 assert.equal(Meta.create(bundle(own,false)).buildReview('faith','carry').active,false);
 // Even with her kit added, Paragon+'s own item text keeps the plan off.
 const r=Meta.create(bundle({...own,abilities:named.abilities})).buildReview('faith','carry');
 assert.equal(r.active,false);assert.ok(r.changed.some(c=>c.startsWith('Item ')));
});
