'use strict';
// 16 Dec 2026 (owner's choice "Build a reader with unchecked rank"): Pred.gg's page-table sample has scoped_statistics
// status 'unconfirmed'. Its rows rank recommendations and calculated tiers with a "rank unconfirmed" label, and every
// reviewed grade stays withheld. Synthetic observations; this fixture never enters a published bundle.
const test = require('node:test'), assert = require('node:assert/strict'), M = require('../engine.js');
const recent = new Date(Date.now() - 2 * 3600000).toISOString();
function bundle(status) {
  const rows = [{slug: 'strong', winRate: 58, matches: 4000}, {slug: 'even', winRate: 50, matches: 3000}, {slug: 'weak', winRate: 44, matches: 4000}];
  const heroes = Object.fromEntries(rows.map(r => [r.slug, {display_name: r.slug, roles_order: ['jungle'], roles: {}}]));
  return {schema: 3, generated_at: recent, patch: '1.19', bracket: {segment: 'gold', label: 'Gold+'}, heroes,
    official: {status: 'verified', live: {version: '1.19'}},
    sources: {pred_scoped: {status, fetched_at: recent}},
    guidance: {status: 'reviewed for current patch', patch: '1.19', meta_review: {bracket: 'gold', bracket_label: 'Gold+', patch: '1.19', mode: 'RANKED', entries: [{slug: 'strong', role: 'jungle', tier: 'S'}]}},
    scoped_statistics: {status, patch: '1.19', hotfixes: [], bracket: 'gold', bracket_label: 'Gold+', gameModes: ['RANKED'],
      roles: {jungle: {status: 'ok', rows: rows.map(r => ({...r, role: 'jungle', fetched_at: recent, source: 'Pred.gg'}))}}}};
}

test('an unconfirmed Pred.gg sample is used, and labelled rank unconfirmed', () => {
  const E = M.create(bundle('unconfirmed')), p = E.performancePolicy();
  assert.equal(p.source, 'pred'); assert.equal(p.unconfirmed, true); assert.equal(p.saved, false); assert.equal(p.currency, 'current');
  assert.match(p.label, /Gold\+ Ranked · rank unconfirmed$/); assert.match(p.note, /rank is unconfirmed and reviewed grades are withheld/);
  const row = E.performance({slug: 'strong', role: 'jungle'});
  assert.equal(row.played, 4000); assert.equal(row.rank_unconfirmed, true);
  const t = E.calculatedTier('strong', 'jungle');
  assert.equal(t.tier, 'S'); assert.equal(t.qualifier, 'rank unconfirmed');
});

test('a reviewed grade stays withheld on an unconfirmed sample, and returns on a confirmed one', () => {
  const held = M.create(bundle('unconfirmed')).metaReview('strong', 'jungle');
  assert.equal(held.active, false); assert.equal(held.tier, null); assert.equal(held.status, 'Pred.gg rank unconfirmed; reviewed grade withheld');
  const confirmed = M.create(bundle('ok'));
  assert.equal(confirmed.metaReview('strong', 'jungle').active, true); assert.equal(confirmed.performancePolicy().unconfirmed, false);
  assert.doesNotMatch(confirmed.performancePolicy().label, /unconfirmed/);
});

test('an unconfirmed sample for another rank or patch is never used', () => {
  const other = bundle('unconfirmed'); other.scoped_statistics.bracket = 'silver';
  assert.notEqual(M.create(other).performancePolicy().source, 'pred');
  const old = bundle('unconfirmed'); old.scoped_statistics.patch = '1.18.2';
  assert.notEqual(M.create(old).performancePolicy().source, 'pred');
});
