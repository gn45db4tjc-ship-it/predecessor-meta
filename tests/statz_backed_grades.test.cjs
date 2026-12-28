'use strict';
// 20 Dec 2026 (owner's decision-card pick "Yes, use Statz Gold+"): while Pred.gg cannot be read, a reviewed grade may be
// authored against Statz's rank sample (meta_review.sample_source 'statz'). Only that source activates it, on the
// review's own rank, patch label and 100 fresh games; a Pred.gg-authored review is never reactivated by Statz.
// Synthetic observations; this fixture never enters a published bundle.
const test = require('node:test'), assert = require('node:assert/strict'), M = require('../engine.js');
const recent = new Date(Date.now() - 2 * 3600000).toISOString();
const judged = new Date(Date.now() - 3 * 3600000).toISOString(); // the sample a grade was judged on
function bundle({source = 'statz', statzPatch = '1.19', played = 1200, pages = 'ok', segment = 'gold', label = 'Gold+'} = {}) {
  const ranked = segment[0].toUpperCase() + segment.slice(1);
  return {schema: 3, generated_at: recent, patch: statzPatch, bracket: {segment, label, statz_ranked_field: [ranked]},
    heroes: {strong: {slug: 'strong', display_name: 'strong', roles_order: ['jungle'],
      roles: {jungle: {status: 'ok', winRate: 53, playedGames: played, fetched_at: recent, patch: statzPatch, ranked, url: 'https://statz.gg/predecessor/heroes/strong/build/jungle/' + segment}}}},
    official: {status: 'verified', live: {version: '1.19'}},
    sources: {statz_hero_pages: {status: pages, fetched_at: recent}, pred_scoped: {status: 'failed'}},
    scoped_statistics: {status: 'failed', patch: null, roles: {}},
    guidance: {status: 'reviewed for current patch', patch: '1.19', meta_review: {...(source ? {sample_source: source} : {}),
      bracket: 'gold', bracket_label: 'Gold+', patch: '1.19', mode: 'RANKED',
      entries: [{slug: 'strong', role: 'jungle', tier: 'A', evidence: {winRate: 53, matches: 1100, fetched_at: judged}}]}}};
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

test('a stale or dateless Statz sample never activates the grade (Codex review of PR 278)', () => {
  const old = new Date(Date.now() - 30 * 24 * 3600000).toISOString();
  const stalePages = bundle(); stalePages.sources.statz_hero_pages.fetched_at = old;
  assert.equal(M.create(stalePages).metaReview('strong', 'jungle').active, false);
  const staleRole = bundle(); staleRole.heroes.strong.roles.jungle.fetched_at = old;
  assert.equal(M.create(staleRole).metaReview('strong', 'jungle').active, false);
  const dateless = bundle(); delete dateless.sources.statz_hero_pages.fetched_at; delete dateless.heroes.strong.roles.jungle.fetched_at;
  assert.equal(M.create(dateless).metaReview('strong', 'jungle').active, false);
});

test('a reconciled partial Statz collection keeps grades for the roles it collected', () => {
  const partial = bundle({pages: 'partial (1 missing)'});
  partial.sources.statz_hero_pages.coverage = {requested: 2, ok: 1, failed: 1, conflicting: 0, usable: true};
  assert.equal(M.create(partial).metaReview('strong', 'jungle').active, true);
  partial.sources.statz_hero_pages.coverage.usable = false;
  assert.equal(M.create(partial).metaReview('strong', 'jungle').active, false);
});

// 21 Dec 2026 (owner's decision-card pick "Yes, grade from notes + 1.18 sample"): an interim review grades the build
// pass's patch (1.19) on Statz's sample still labelled 1.18. It follows the build pass's readiness, not the 1.18 packet's.
function interim({statzPatch = '1.18', samplePatch = '1.18', fingerprint = 'a'.repeat(64), reviewedAt = recent} = {}) {
  const b = bundle({statzPatch});
  b.guidance.patch = '1.18';
  Object.assign(b.guidance.meta_review, {patch: '1.19', sample_patch: samplePatch});
  b.guidance.build_patch_review = {patch: '1.19', reviewed_at: reviewedAt, article_fingerprints: {'1.19': 'a'.repeat(64)}};
  b.official.articles = [{version: '1.19', status: 'live', fingerprint}];
  return b;
}

test('an interim review is active on its 1.18-labelled Statz sample while the 1.19 build pass is ready', () => {
  const r = M.create(interim()).metaReview('strong', 'jungle');
  assert.equal(r.active, true); assert.equal(r.tier, 'A'); assert.equal(r.sample_patch, '1.18'); assert.equal(r.patch, '1.19');
});

test('an interim review stays active once Statz labels the live patch, and the move rule still applies', () => {
  assert.equal(M.create(interim({statzPatch: '1.19'})).metaReview('strong', 'jungle').active, true);
  const moved = interim({statzPatch: '1.19'}); moved.heroes.strong.roles.jungle.winRate = 57;
  const r = M.create(moved).metaReview('strong', 'jungle');
  assert.equal(r.active, false); assert.equal(r.evidenceMoved, true);
});

test('an interim review never activates on another sample label, an unready build pass or a Pred.gg sample', () => {
  assert.equal(M.create(interim({statzPatch: '1.17'})).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(interim({fingerprint: 'b'.repeat(64)})).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(interim({reviewedAt: new Date(Date.now() + 3600000).toISOString()})).metaReview('strong', 'jungle').active, false);
  const pred = interim(); delete pred.guidance.meta_review.sample_source;
  assert.equal(M.create(pred).metaReview('strong', 'jungle').active, false);
  const plain = bundle({statzPatch: '1.18'}); plain.guidance.patch = '1.18';
  assert.equal(M.create(plain).metaReview('strong', 'jungle').active, false);
});

// PR 281 verification: the role row must carry its own cohort. A row copied from another rank, labelled with a third
// patch, or without its own date never borrows the enclosing collection's identity.
test('a Statz-backed grade is withheld when the role row names another rank, patch or no date', () => {
  for (const make of [bundle, interim]) {
    assert.equal(M.create(make()).metaReview('strong', 'jungle').active, true);
    const silver = make(); Object.assign(silver.heroes.strong.roles.jungle, {ranked: 'Silver', url: 'https://statz.gg/predecessor/heroes/strong/build/jungle/silver', playedGames: 3357});
    assert.equal(M.create(silver).metaReview('strong', 'jungle').active, false);
    const silverUrl = make(); silverUrl.heroes.strong.roles.jungle.url = 'https://statz.gg/predecessor/heroes/strong/build/jungle/silver';
    assert.equal(M.create(silverUrl).metaReview('strong', 'jungle').active, false);
    const third = make(); third.heroes.strong.roles.jungle.patch = '1.20';
    assert.equal(M.create(third).metaReview('strong', 'jungle').active, false);
    const unlabelled = make(); delete unlabelled.heroes.strong.roles.jungle.patch;
    assert.equal(M.create(unlabelled).metaReview('strong', 'jungle').active, false);
    const undated = make(); delete undated.heroes.strong.roles.jungle.fetched_at;
    assert.equal(M.create(undated).metaReview('strong', 'jungle').active, false);
  }
});

// 24 Dec 2026 (Muse review of PR 281): the rank field is checked on its own, a collection that does not name its Statz
// field proves nothing, an interim review needs a sample label distinct from its patch, and a grade never activates on a
// role sample older than the one it was judged on (so grades rechecked on Statz's 1.19 sample ignore earlier collections).
test('the role row rank field alone withholds a Statz-backed grade', () => {
  for (const make of [bundle, interim]) {
    const ranked = make(); ranked.heroes.strong.roles.jungle.ranked = 'Silver';
    assert.equal(M.create(ranked).metaReview('strong', 'jungle').active, false);
    const unnamed = make(); delete unnamed.bracket.statz_ranked_field;
    assert.equal(M.create(unnamed).metaReview('strong', 'jungle').active, false);
  }
});

test('an interim review whose sample label equals its patch is not interim', () => {
  const same = interim({samplePatch: '1.19'});
  assert.equal(M.create(same).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(same).metaReview('strong', 'jungle').sample_patch, null);
});

test('a Statz grade never activates on a role sample older than the one it was judged on', () => {
  const earlier = new Date(Date.now() - 4 * 3600000).toISOString();
  for (const make of [bundle, interim]) {
    const older = make(); older.heroes.strong.roles.jungle.fetched_at = earlier;
    const r = M.create(older).metaReview('strong', 'jungle');
    assert.equal(r.active, false); assert.equal(r.status, 'Review covers a different cohort');
    const undatedReview = make(); delete undatedReview.guidance.meta_review.entries[0].evidence.fetched_at;
    assert.equal(M.create(undatedReview).metaReview('strong', 'jungle').active, false);
    const same = make(); same.heroes.strong.roles.jungle.fetched_at = judged;
    assert.equal(M.create(same).metaReview('strong', 'jungle').active, true);
  }
});

// Codex VERIFY-7 on eb85103: Date.parse accepted lenient dates ('yesterday' is NaN, but 'Dec 23 2026' or a zone-less
// time parse), so a grade could activate on a date the validator should reject. Only a zoned ISO date-time counts.
test('a grade never activates on a lenient or zone-less date', () => {
  const zoneless = judged.replace(/Z$/, ''), loose = new Date(judged).toUTCString();
  for (const value of [zoneless, loose, '2026-12-23', 20261223]) {
    const b = bundle(); b.guidance.meta_review.entries[0].evidence.fetched_at = value;
    assert.equal(M.create(b).metaReview('strong', 'jungle').active, false, String(value));
    const r = bundle(); r.heroes.strong.roles.jungle.fetched_at = value;
    assert.equal(M.create(r).metaReview('strong', 'jungle').active, false, 'role ' + String(value));
  }
});

// Codex VERIFY-4 on PR 281: an interim review is interim only in the validator's form (sample label = the strategy
// packet's patch, graded patch = the build pass's), so an arbitrary third label never widens the cohort.
test('a malformed third interim label never widens the cohort', () => {
  const third = interim({statzPatch: '1.17', samplePatch: '1.17'});
  assert.equal(M.create(third).metaReview('strong', 'jungle').active, false);
  assert.equal(M.create(third).metaReview('strong', 'jungle').sample_patch, null);
  const otherPass = interim(); otherPass.guidance.build_patch_review.patch = '1.20';
  assert.equal(M.create(otherPass).metaReview('strong', 'jungle').sample_patch, null);
  assert.equal(M.create(interim()).metaReview('strong', 'jungle').active, true);
});

test('a grade names the label of the sample it was judged on, not the loaded one', () => {
  const b = interim({statzPatch: '1.19'}); b.guidance.meta_review.entries[0].evidence.patch = '1.19';
  assert.equal(M.create(b).metaReview('strong', 'jungle').judged_patch, '1.19');
  assert.equal(M.create(interim()).metaReview('strong', 'jungle').judged_patch, null);
});

test('the grade dialog labels the judged sample and names a different loaded label separately', () => {
  const src = require('fs').readFileSync(require('path').join(__dirname, '..', 'ui.js'), 'utf8');
  const line = src.split('\n').find(l => l.includes("on Statz's"));
  assert.match(line, /sample\$\{r\.judged_patch\?` labelled \$\{esc\(r\.judged_patch\)\}`/);
  assert.match(line, /shown on a sample labelled \$\{esc\(r\.current\.patch\)\}/);
  assert.doesNotMatch(line, /sample\$\{r\.current\?\.patch\?` labelled/);
});

test('on the website a grade stays when the whole publication gets old, because its sample was fresh when collected', () => {
  const at = days => new Date(Date.now() - days * 24 * 3600000).toISOString(), site = {keepCollectedGrades: true};
  const aged = (collected, sample, options) => {
    const b = bundle(); b.generated_at = typeof collected === 'string' ? collected : at(collected);
    b.sources.statz_hero_pages.fetched_at = at(sample); b.heroes.strong.roles.jungle.fetched_at = at(sample);
    b.guidance.meta_review.entries[0].evidence.fetched_at = at(sample + 1);
    return M.create(b, options).metaReview('strong', 'jungle');
  };
  assert.equal(aged(90, 90.5, site).active, true); assert.equal(aged(90, 90.5, site).tier, 'A');
  assert.equal(aged(90, 93, site).active, false, 'a sample already old at collection stays out');
  assert.equal(aged(0, 3, site).active, false, 'an old sample in a fresh publication stays out');
  assert.equal(aged(-1, 3, site).active, false, 'a publication dated in the future does not make an old sample fresh');
  assert.equal(aged(0, 0.1, site).active, true);
  for (const date of ['', 'Dec 27, 2026', at(0).slice(0, 10), at(0).slice(0, 19)]) assert.equal(aged(date, 0.1, site).active, false, 'not a zoned collection date: ' + date);
  assert.equal(aged(90, 90.5).active, false, 'the Windows app and exported snapshots judge by the time of reading');
  assert.equal(aged(0, 0.1).active, true);
});

test('only the website asks to keep collected grades, and it does so for every engine it builds from data', () => {
  const read = file => require('fs').readFileSync(require('path').join(__dirname, '..', file), 'utf8'), site = read('static_client.js');
  assert.match(site, /const GRADES = \{keepCollectedGrades: true\};/);
  const calls = [...site.matchAll(/MetaEngine\.create\(([^)]*)\)/g)].map(m => m[1]);
  assert.ok(calls.includes('B, GRADES') && calls.every(c => c === 'null' || /, GRADES$/.test(c)), calls.join(' | '));
  assert.doesNotMatch(read('ui.js') + read('mobile.js') + read('companion_simple.js'), /keepCollectedGrades/);
});
