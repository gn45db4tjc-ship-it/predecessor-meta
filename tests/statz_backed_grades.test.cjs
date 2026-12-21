'use strict';
// 20 Dec 2026 (owner's decision-card pick "Yes, use Statz Gold+"): while Pred.gg cannot be read, a reviewed grade may be
// authored against Statz's rank sample (meta_review.sample_source 'statz'). Only that source activates it, on the
// review's own rank, patch label and 100 fresh games; a Pred.gg-authored review is never reactivated by Statz.
// Synthetic observations; this fixture never enters a published bundle.
const test = require('node:test'), assert = require('node:assert/strict'), M = require('../engine.js');
const recent = new Date(Date.now() - 2 * 3600000).toISOString();
function bundle({source = 'statz', statzPatch = '1.19', played = 1200, pages = 'ok', segment = 'gold', label = 'Gold+'} = {}) {
  return {schema: 3, generated_at: recent, patch: statzPatch, bracket: {segment, label},
    heroes: {strong: {slug: 'strong', display_name: 'strong', roles_order: ['jungle'],
      roles: {jungle: {status: 'ok', winRate: 53, playedGames: played, fetched_at: recent, url: 'https://statz.gg/predecessor/heroes/strong/build/jungle/gold'}}}},
    official: {status: 'verified', live: {version: '1.19'}},
    sources: {statz_hero_pages: {status: pages, fetched_at: recent}, pred_scoped: {status: 'failed'}},
    scoped_statistics: {status: 'failed', patch: null, roles: {}},
    guidance: {status: 'reviewed for current patch', patch: '1.19', meta_review: {...(source ? {sample_source: source} : {}),
      bracket: 'gold', bracket_label: 'Gold+', patch: '1.19', mode: 'RANKED',
      entries: [{slug: 'strong', role: 'jungle', tier: 'A', evidence: {winRate: 53, matches: 1100}}]}}};
}

test('a Statz-authored grade is active on a fresh Statz sample of the same rank and patch', () => {
  const r = M.create(bundle()).metaReview('strong', 'jungle');
  assert.equal(r.active, true); assert.equal(r.tier, 'A'); assert.equal(r.sample_source, 'statz');
  assert.equal(r.current.source, 'Statz'); assert.equal(r.current.played, 1200);
});

test('a Statz sample still labelled with the previous patch keeps the grade withheld', () => {
  const r = M.create(bundle({statzPatch: '1.18'})).metaReview('strong', 'jungle');
  assert.equal(r.active, false); assert.equal(r.tier, null); assert.equal(r.reviewed_tier, 'A');
});

test('a retained, thin or other-rank Statz sample never activates the grade', () => {
  assert.equal(M.create(bundle({pages: 'retained'})).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(bundle({played: 99})).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(bundle({segment: 'silver', label: 'Silver+'})).metaReview('strong', 'jungle').active, false);
});

test('a Pred.gg-authored review is not reactivated by a Statz sample', () => {
  const r = M.create(bundle({source: null})).metaReview('strong', 'jungle');
  assert.equal(r.active, false); assert.equal(r.sample_source, 'pred');
});
