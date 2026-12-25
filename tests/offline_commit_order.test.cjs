'use strict';
/* PRED-M11 (Codex audit #239 F16): an older tab must not replace a newer saved publication.
   One tab fetched the old manifest just before a deploy and reached the shared offline store after another tab had
   saved the new one. Even with serialized writes, the old tab overwrote the saved manifest and deleted the newer
   bundle, so the next offline launch served the older publication. commitNow now refuses an older publication unless
   the site itself serves it again (a verified rollback). The saving code runs here in a sandbox with an in-memory store. */
const test = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'static_client.js'), 'utf8').replace(/\r\n/g, '\n');
const SITE = 'https://example.test/predecessor-meta/';
const start = SOURCE.indexOf("  const DATA_CACHE = 'predecessor-meta-data-v1';"), end = SOURCE.indexOf('  // ---- Evidence annexes');
assert.ok(start > 0 && end > start, 'the offline saving code was found');
const siteStart = SOURCE.indexOf('  function siteURL(path) {'), SITE_URL = SOURCE.slice(siteStart, SOURCE.indexOf('\n  }\n', siteStart) + 4);
assert.ok(siteStart > 0 && /Invalid publication path/.test(SITE_URL), 'the page siteURL was found');

function store() {
  // Like the Cache API, the store keeps each response's headers with its body; `entries` maps an address to the body.
  const entries = new Map(), headers = new Map();
  const cache = {
    match: async url => entries.has(String(url)) ? new Response(entries.get(String(url)), {headers: headers.get(String(url))}) : undefined,
    put: async (url, response) => { headers.set(String(url), [...response.headers]); entries.set(String(url), await response.text()); },
    delete: async url => entries.delete(String(url)),
    keys: async () => [...entries.keys()].map(url => ({url}))};
  return {entries, caches: {open: async () => cache}};
}

const EARLIER = fs.readFileSync(path.join(__dirname, 'fixtures', 'commit-2.59.0.js'), 'utf8').replace(/\r\n/g, '\n');

function client(shared, liveManifest, beforePut = null, {beforeKeys = null, served = null, beforeDelete = null, code = SOURCE.slice(start, end)} = {}) {
  // beforePut lets a test hold one tab at a chosen write while another tab runs (an interleaving without Web Locks);
  // beforeKeys does the same at a listing of the store, and beforeDelete at a removal. `served` is the server's Date
  // on the live manifest. Both it and liveManifest may be functions, for a site that changes during a run.
  const now = value => typeof value === 'function' ? value() : value;
  const caches = !beforePut && !beforeKeys && !beforeDelete ? shared.caches : {open: async name => {
    const cache = await shared.caches.open(name);
    return {...cache, put: async (url, response) => { if (beforePut) await beforePut(String(url)); return cache.put(url, response); },
      keys: async () => { if (beforeKeys) await beforeKeys(); return cache.keys(); },
      delete: async url => { if (beforeDelete) await beforeDelete(String(url)); return cache.delete(url); }};
  }};
  const sandbox = {caches, Response, URL, JSON, Date, Set, Object, console, navigator: {},
    WeakMap, Math, Promise, fetch: async () => now(liveManifest) ? new Response(JSON.stringify(now(liveManifest)), {status: 200, headers: now(served) ? {Date: now(served)} : {}}) : (() => { throw new Error('offline'); })(),
    S: {bracket: 'gold'}, site: {}, connectionLost: false, APP_CONFIG: {manifest: 'manifest.json'},
    baseURL: SITE, publicationBytes: (entry, url) => url === entry.url || url === entry.projection?.core?.url};
  // The page's own siteURL, which accepts only published paths (Codex review of #241 at bbed6ae: a stand-in that
  // accepted any path hid that the manifest copies could not be saved at all).
  vm.runInNewContext(SITE_URL + '\n' + code + '\nthis.commitNow = commitNow; this.commitPublication = commitPublication; this.noteServed = typeof noteServed === "function" ? noteServed : undefined; this.olderPublication = typeof olderPublication === "function" ? olderPublication : undefined; this.serialCommit = typeof serialCommit === "function" ? serialCommit : undefined;', sandbox);
  return sandbox;
}

const sha = c => c.repeat(64);
function publication(stamp, c) {
  const entry = {status: 'available', sha256: sha(c), url: 'bundles/gold-' + sha(c) + '.json', generated_at: stamp};
  return {manifest: {published_at: stamp, cohorts: {gold: entry}}, entry, loaded: {url: entry.url, bytes: '{"bundle":"' + c + '"}'}};
}

test('F16: an older publication never overwrites a newer one another tab saved', async () => {
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
  const tabB = client(shared, newer.manifest), tabA = client(shared, newer.manifest);
  assert.equal(await tabB.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), true);
  assert.equal(await tabA.commitNow(older.manifest, 'gold', older.entry, older.loaded), 'superseded');
  const saved = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.equal(saved.published_at, newer.manifest.published_at);
  assert.ok(shared.entries.has(SITE + newer.entry.url), 'the newer bundle is still saved');
  assert.ok(!shared.entries.has(SITE + older.entry.url), 'the older bundle was not written beside it');
});

test('F16: a verified online rollback is saved', async () => {
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  const tab = client(shared, rolledBack.manifest);   // the site now serves the older publication again
  assert.equal(await tab.commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded), true);
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at);
  const copies = [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/'));
  assert.deepEqual(copies.map(url => JSON.parse(shared.entries.get(url)).published_at), [rolledBack.manifest.published_at],
    'the newer copy is removed, so no later read brings the newer publication back');
});

test('F16: offline, an older publication is refused', async () => {
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  assert.equal(await client(shared, null).commitNow(older.manifest, 'gold', older.entry, older.loaded), 'superseded');
});

test('F16: a damaged saved manifest never lets an older publication replace a newer saved copy', async () => {
  // Codex verify of PR #241 at 0376232: the main copy lost its date, so it hid the newer named copy.
  for (const damage of [{published_at: undefined}, {published_at: null}, {published_at: 'not a date'}, {published_at: 5e20}, {cohorts: undefined}, {cohorts: null}, {cohorts: []}, {cohorts: {gold: null}}, {cohorts: {gold: 'x'}}]) {
    const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
    await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
    const main = SITE + 'manifest.json', copies = () => [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/'));
    assert.equal(copies().length, 1);
    shared.entries.set(main, JSON.stringify({...newer.manifest, ...damage}));
    const label = JSON.stringify(damage) + Object.keys(damage);
    assert.equal(await client(shared, null).commitNow(older.manifest, 'gold', older.entry, older.loaded), 'superseded', label);
    assert.ok(shared.entries.has(SITE + newer.entry.url), label);
    assert.deepEqual(copies().map(url => JSON.parse(shared.entries.get(url)).published_at), [newer.manifest.published_at], label);
    // A damaged publication is itself never saved over the newer one.
    shared.entries.set(main, JSON.stringify(newer.manifest));
    assert.notEqual(await client(shared, null).commitNow({...older.manifest, ...damage}, 'gold', older.entry, older.loaded), true, label);
    assert.equal(JSON.parse(shared.entries.get(main)).published_at, newer.manifest.published_at, label);
  }
});

test('F16: equal or undated publications are not "older"', () => {
  const {olderPublication} = client(store(), null);
  assert.equal(olderPublication({published_at: '2026-11-27T09:00:00Z'}, {published_at: '2026-11-27T09:00:00Z'}), false);
  assert.equal(olderPublication({}, {published_at: '2026-11-27T09:00:00Z'}), false);
  assert.equal(olderPublication({published_at: '2026-11-27T08:00:00Z'}, null), false);
});

test('F16: without Web Locks, overlapping commits never leave the older publication saved', async () => {
  // Two tabs, no navigator.locks: both read the empty saved manifest before either writes. The older one must not
  // replace the newer save or delete the newer bundle, whichever order their writes land in.
  for (const first of ['newer', 'older']) {
    const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
    const tabNew = client(shared, newer.manifest), tabOld = client(shared, newer.manifest);
    const runNew = () => tabNew.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
    const runOld = () => tabOld.commitNow(older.manifest, 'gold', older.entry, older.loaded);
    await Promise.all(first === 'newer' ? [runNew(), runOld()] : [runOld(), runNew()]);
    const saved = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
    assert.equal(saved.published_at, newer.manifest.published_at, first + ' first: the newer manifest is saved');
    assert.ok(shared.entries.has(SITE + newer.entry.url), first + ' first: the newer bundle is still saved');
  }
});

test('F16: without Web Locks, one tab runs its own commits one at a time', async () => {
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
  const tab = client(shared, newer.manifest);
  let running = 0, most = 0;
  const original = tab.commitNow;
  tab.commitNow = async (...args) => { running++; most = Math.max(most, running); try { return await original(...args); } finally { running--; } };
  await Promise.all([tab.serialCommit(() => tab.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded)),
    tab.serialCommit(() => tab.commitNow(older.manifest, 'gold', older.entry, older.loaded))]);
  assert.equal(most, 1, 'the second commit waited for the first');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, newer.manifest.published_at);
});

test('F16: a rank unchanged in a newer saved publication is still saved for offline use', async () => {
  // Codex review of #241 at 2519bdc: tab A loaded Gold from P1 while tab B saved Silver from the newer P2, and P2
  // lists exactly the same Gold bundle. The newer manifest stands, and Gold's verified bytes are saved under it.
  const shared = store(), gold = publication('2026-11-27T08:23:00Z', 'a');
  const silverEntry = {status: 'available', sha256: sha('c'), url: 'bundles/silver-' + sha('c') + '.json', generated_at: '2026-11-27T09:23:00Z'};
  const newer = {published_at: '2026-11-27T09:23:00Z', cohorts: {gold: gold.entry, silver: silverEntry}};
  const older = {published_at: gold.manifest.published_at, cohorts: {gold: gold.entry, silver: silverEntry}};
  const tabB = client(shared, newer), tabA = client(shared, newer);
  tabB.S.bracket = 'silver';
  assert.equal(await tabB.commitNow(newer, 'silver', silverEntry, {url: silverEntry.url, bytes: '{"bundle":"c"}'}), true);
  assert.equal(await tabA.commitNow(older, 'gold', gold.entry, gold.loaded), true, 'the unchanged rank counts as saved');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, newer.published_at, 'the newer manifest stands');
  assert.ok(shared.entries.has(SITE + gold.entry.url), 'the Gold bundle the newer manifest describes is saved');
  assert.ok(shared.entries.has(SITE + silverEntry.url), 'the Silver bundle is still saved');
});

test('F16: a changed rank from an older publication is still refused and not saved', async () => {
  const shared = store(), oldGold = publication('2026-11-27T08:23:00Z', 'a'), newGold = publication('2026-11-27T09:23:00Z', 'b');
  await client(shared, newGold.manifest).commitNow(newGold.manifest, 'gold', newGold.entry, newGold.loaded);
  assert.equal(await client(shared, newGold.manifest).commitNow(oldGold.manifest, 'gold', oldGold.entry, oldGold.loaded), 'superseded');
  assert.ok(!shared.entries.has(SITE + oldGold.entry.url));
});

test('F16: without Web Locks, an older tab that writes after the newer tab finished never stands', async () => {
  // Muse review of #241 at ce4997e: the older tab checked the saved manifest, the newer tab then saved, checked and
  // pruned, and only after that did the older tab write. Its manifest used to stand, with its bundle kept.
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), older = publication('2026-11-27T08:23:00Z', 'a');
  let reached, release;
  const atWrite = new Promise(resolve => { reached = resolve; }), go = new Promise(resolve => { release = resolve; });
  const hold = async url => { if (url.includes('/saved-manifests/') || url === SITE + 'manifest.json') { reached(); await go; } };
  const tabOld = client(shared, newer.manifest, hold), tabNew = client(shared, newer.manifest);
  const oldRun = tabOld.commitNow(older.manifest, 'gold', older.entry, older.loaded);
  await atWrite;                                   // the older tab has passed every check and is about to write
  assert.equal(await tabNew.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), true);
  release();
  assert.equal(await oldRun, 'superseded');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, newer.manifest.published_at, 'the main copy is the newer one');
  assert.ok(shared.entries.has(SITE + newer.entry.url), 'the newer bundle is still saved');
  // Without Web Locks no saved bundle is removed (Muse review at 307c8db); the older bundle is left unused.
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).cohorts.gold.url, newer.entry.url, 'the older bundle is not the one described');
  const copies = [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/'));
  assert.deepEqual(copies.map(url => JSON.parse(shared.entries.get(url)).published_at), [newer.manifest.published_at]);
});

test('F16: a manifest copy is named by its publication and never overwritten by another', async () => {
  const shared = store(), first = publication('2026-11-27T08:23:00Z', 'a'), second = publication('2026-11-27T09:23:00Z', 'b');
  const tab = client(shared, null);
  await tab.commitNow(first.manifest, 'gold', first.entry, first.loaded, true);
  await tab.commitNow(second.manifest, 'gold', second.entry, second.loaded, true);
  const copies = [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/'));
  assert.deepEqual(copies, [SITE + 'saved-manifests/2026-11-27T09-23-00Z.json'], 'under Web Locks the older copy is pruned by the newer save');
  // Without Web Locks a commit removes no other publication's file on its own judgment (VERIFY-4 h); the newer stands.
  const unlocked = store();
  await client(unlocked, null).commitNow(first.manifest, 'gold', first.entry, first.loaded);
  await client(unlocked, null).commitNow(second.manifest, 'gold', second.entry, second.loaded);
  assert.equal([...unlocked.entries.keys()].filter(url => url.includes('/saved-manifests/')).length, 2);
  assert.equal(JSON.parse(unlocked.entries.get(SITE + 'manifest.json')).published_at, second.manifest.published_at);
});

test('F16: a stale tab holding the withdrawn newer publication cannot undo a saved rollback', async () => {
  // Muse review of #241 at a3498fc: the live check ran only for an older incoming publication, so after a verified
  // rollback a tab still holding the newer, no longer served, publication overwrote it unchecked.
  const newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  for (const live of [rolledBack.manifest, null]) {   // the site serves the rollback, or the stale tab is offline
    const shared = store();
    await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
    assert.equal(await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded), true);
    const marked = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
    assert.deepEqual(marked.saved_rollback, {withdrawn: newer.manifest.published_at}, 'the rollback names what it withdrew');
    assert.equal(await client(shared, live).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), 'superseded', live ? 'online' : 'offline');
    assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at);
    assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is still saved');
    assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).cohorts.gold.url, rolledBack.entry.url, 'the withdrawn bundle is not the one described');
  }
});

test('F16: after a rollback, a re-save keeps its mark and a new release replaces it', async () => {
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const next = publication('2026-11-27T10:23:00Z', 'c');
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  assert.equal(await client(shared, null).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded), true);
  assert.deepEqual(JSON.parse(shared.entries.get(SITE + 'manifest.json')).saved_rollback, {withdrawn: newer.manifest.published_at});
  // The site was withdrawn back while it was being served again by a stale tab that is now served: it saves.
  assert.equal(await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), true, 'a served re-release saves');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).saved_rollback, undefined);
  await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  assert.equal(await client(shared, null).commitNow(next.manifest, 'gold', next.entry, next.loaded), true, 'a release newer than the withdrawn one saves offline');
  const saved = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.equal(saved.published_at, next.manifest.published_at);
  assert.equal(saved.saved_rollback, undefined);
});

test('F16: a rollback that lands between a tab\'s copy and main writes still stands', async () => {
  // Muse review of #241 at 0634819: write() puts this publication's copy, then the main manifest. A verified
  // rollback that completed between the two had its main copy overwritten by the withdrawn publication.
  const shared = store(), newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  let reached, release;
  const atMain = new Promise(resolve => { reached = resolve; }), go = new Promise(resolve => { release = resolve; });
  const hold = async url => { if (url === SITE + 'manifest.json') { reached(); await go; } };
  const stale = client(shared, rolledBack.manifest, hold);   // the site already serves the rollback again
  const staleRun = stale.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  await atMain;                                    // its copy is written; its main write waits
  assert.equal(await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded), true);
  release();
  assert.equal(await staleRun, 'superseded');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at, 'the rollback stands');
  assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is still saved');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).cohorts.gold.url, rolledBack.entry.url, 'the withdrawn bundle is not the one described');
  const copies = [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/'));
  assert.deepEqual(copies.map(url => JSON.parse(shared.entries.get(url)).published_at), [rolledBack.manifest.published_at]);
});

test('F16: a stale tab that runs while the rollback tab is paused before its main write cannot undo it', async () => {
  // Muse review of #241 at 54c017c: the rollback tab had written its copy (marked saved_rollback.withdrawn) but not
  // main; the stale tab saw only the date-newest manifest, the withdrawn one, and wrote over the rollback.
  const newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  for (const live of [rolledBack.manifest, null]) {
    const shared = store();
    await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
    let reached, release;
    const atMain = new Promise(resolve => { reached = resolve; }), go = new Promise(resolve => { release = resolve; });
    const hold = async url => { if (url === SITE + 'manifest.json') { reached(); await go; } };
    const rollbackRun = client(shared, rolledBack.manifest, hold).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
    await atMain;                                  // the rollback's copy is written; its main write waits
    assert.equal(await client(shared, live).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), 'superseded', live ? 'online' : 'offline');
    release();
    assert.equal(await rollbackRun, true);
    assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at, 'the rollback stands');
    assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is still saved');
    assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).cohorts.gold.url, rolledBack.entry.url, 'the withdrawn bundle is not the one described');
  }
});

test('F16: a rollback never withdraws a release published after its live check', async () => {
  // Codex verify of #241 at 7e8659d (VERIFY-4 h): an older rollback tab passed its live check, paused, and a still
  // newer release was saved in the gap; the rollback then withdrew that release, removed its copy and bundle, and left
  // the older publication in main. A rollback now withdraws only publications dated before the site served it.
  const shared = store(), withdrawn = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const release = publication('2026-11-27T10:23:00Z', 'c');
  await client(shared, withdrawn.manifest).commitNow(withdrawn.manifest, 'gold', withdrawn.entry, withdrawn.loaded);
  let reached, go;
  const atTarget = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
  const hold = async url => { if (url === SITE + rolledBack.entry.url) { reached(); await resume; } };
  const rollbackRun = client(shared, rolledBack.manifest, hold, {served: 'Fri, 27 Nov 2026 09:30:00 GMT'})
    .commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  await atTarget;                                   // checked against the site at 09:30; now paused
  assert.equal(await client(shared, release.manifest).commitNow(release.manifest, 'gold', release.entry, release.loaded), true);
  go();
  assert.equal(await rollbackRun, 'superseded');
  const main = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.equal(main.published_at, release.manifest.published_at, 'the newer release stands');
  assert.ok(shared.entries.has(SITE + release.entry.url), 'the newer release keeps its bundle');
  assert.ok([...shared.entries.keys()].some(url => url.includes('saved-manifests/2026-11-27T10-23-00Z')), 'and its copy');
});

test('F16: a stale tab paused after choosing what to clean cannot remove a rollback written meanwhile', async () => {
  // Codex verify of #241 at 7e8659d (VERIFY-4 h): a tab re-saving the withdrawn publication chose its cleanup, paused;
  // a verified rollback wrote its marked copy and paused before main; the stale tab resumed and removed the marked
  // copy and its bundle. Without Web Locks a commit now removes no other publication's files on its own judgment.
  const newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const shared = store();
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  let wroteMain = false, listings = 0, staleHeld, staleGo, rollbackHeld, rollbackGo;
  const staleAt = new Promise(resolve => { staleHeld = resolve; }), staleResume = new Promise(resolve => { staleGo = resolve; });
  const rollbackAt = new Promise(resolve => { rollbackHeld = resolve; }), rollbackResume = new Promise(resolve => { rollbackGo = resolve; });
  // The stale tab holds at its second listing after its main write: after it has read what stands, before cleanup.
  const stale = client(shared, null, async url => { if (url === SITE + 'manifest.json') wroteMain = true; },
    {beforeKeys: async () => { if (wroteMain && ++listings === 2) { staleHeld(); await staleResume; } }});
  const staleRun = stale.commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  const first = await Promise.race([staleAt.then(() => 'held'), staleRun.then(() => 'done')]);
  const rollbackRun = client(shared, rolledBack.manifest, async url => { if (url === SITE + 'manifest.json') { rollbackHeld(); await rollbackResume; } })
    .commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  await rollbackAt;                                 // the rollback's marked copy and bundle are written; main waits
  staleGo();
  await staleRun;
  assert.ok([...shared.entries.keys()].some(url => url.includes('--withdrew-')), 'the marked copy is still saved (' + first + ')');
  assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is still saved');
  rollbackGo();
  assert.equal(await rollbackRun, true);
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at, 'the rollback stands');
  assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is still saved');
});

test('F16: a delayed unmarked save of the same publication never hides a rollback mark', async () => {
  // Codex verify of #241 at 7e8659d (VERIFY-4 h): a tab saving the rolled-back publication from before the rollback
  // wrote its unmarked copy over the rollback's marked one, so a stale tab could then save the withdrawn publication.
  const newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const shared = store();
  let reached, go;
  const atCopy = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
  const hold = async url => { if (url.includes('/saved-manifests/')) { reached(); await resume; } };
  const earlyRun = client(shared, null, hold).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  await atCopy;                                     // it read the store before anything newer was saved
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded);
  assert.equal(await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded), true);
  go();
  assert.equal(await earlyRun, true);
  assert.equal(await client(shared, null).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded), 'superseded', 'the withdrawn publication stays withdrawn offline');
  assert.equal(JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at, rolledBack.manifest.published_at);
});

test('F16: without Web Locks, a rollback removes no bundle another rank of a newer release still lists', async () => {
  // Muse reviews of #241 at 29927c9 and 307c8db: without Web Locks, the rollback's cleanup removed the bundle of the
  // publication it withdrew. A newer release saved by another tab for a different rank listed the same checksum-named
  // bundle for this one, and its manifest could land after any check the rollback made, so the standing release had no
  // saved bundle for that rank offline. Without Web Locks no saved bundle is removed now.
  const withdrawn = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const silver = {status: 'available', sha256: sha('d'), url: 'bundles/silver-' + sha('d') + '.json', generated_at: '2026-11-27T10:23:00Z'};
  const release = {published_at: '2026-11-27T10:23:00Z', cohorts: {gold: withdrawn.entry, silver}};
  // The release tab reads what is saved (the Gold bundle is there) and pauses before writing its manifest; the rollback
  // reaches its cleanup and, if it removes the bundle at all, does so and finishes while the release is paused.
  const shared = store();
  await client(shared, withdrawn.manifest).commitNow(withdrawn.manifest, 'gold', withdrawn.entry, withdrawn.loaded);
  let releaseHeld, releaseGo, rollbackHeld, rollbackGo;
  const atCopy = new Promise(resolve => { releaseHeld = resolve; }), releaseResume = new Promise(resolve => { releaseGo = resolve; });
  const atDelete = new Promise(resolve => { rollbackHeld = resolve; }), rollbackResume = new Promise(resolve => { rollbackGo = resolve; });
  const tab = client(shared, release, async url => { if (url.includes('/saved-manifests/')) { releaseHeld(); await releaseResume; } });
  tab.S.bracket = 'silver';
  const rollback = client(shared, rolledBack.manifest, null, {served: 'Fri, 27 Nov 2026 09:30:00 GMT',
    beforeDelete: async url => { if (url === SITE + withdrawn.entry.url) { rollbackHeld(); await rollbackResume; } }});
  const rollbackRun = rollback.commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded);
  const first = await Promise.race([atDelete.then(() => 'at delete'), rollbackRun.then(() => 'done')]);
  const releaseRun = tab.commitNow(release, 'silver', silver, {url: silver.url, bytes: '{"bundle":"d"}'});
  await atCopy;                                     // the release saw the Gold bundle saved; its manifest waits
  rollbackGo();
  await rollbackRun;                                // the rollback finished while the release was paused
  releaseGo();
  assert.equal(await releaseRun, true);
  const main = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.equal(main.published_at, release.published_at, 'the newer release stands');
  assert.ok(shared.entries.has(SITE + main.cohorts.gold.url), 'the Gold bundle it lists is saved (' + first + ')');
});

test('F16: without Web Locks, a superseded tab never removes the bundle it wrote once a newer release lists it', async () => {
  // Codex review of #241 at 307c8db: a stale tab wrote bundle A, lost to P2 (naming B) and paused at removing A; a
  // third tab then saved P3 naming A, leaving A as it was because it was already saved. The stale tab resumed and
  // removed A, so the standing P3 had no saved bundle offline.
  const stale = publication('2026-11-27T08:23:00Z', 'a'), p2 = publication('2026-11-27T09:23:00Z', 'b');
  const p3 = {published_at: '2026-11-27T10:23:00Z', cohorts: {gold: stale.entry}};
  const shared = store();
  let reached, go, wroteA = false;
  const atDelete = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
  // The stale tab passes its check, then P2 is saved before it writes its manifest.
  const staleTab = client(shared, null, async url => { if (url === SITE + stale.entry.url && !wroteA) { wroteA = true; return; }
    if (url.includes('/saved-manifests/') && wroteA && !shared.entries.has(SITE + p2.entry.url)) await client(shared, p2.manifest).commitNow(p2.manifest, 'gold', p2.entry, p2.loaded); },
    {beforeDelete: async url => { if (url === SITE + stale.entry.url) { reached(); await resume; } }});
  const staleRun = staleTab.commitNow(stale.manifest, 'gold', stale.entry, stale.loaded);
  const first = await Promise.race([atDelete.then(() => 'at delete'), staleRun.then(() => 'done')]);
  assert.equal(await client(shared, p3).commitNow(p3, 'gold', stale.entry, stale.loaded), true);
  go();
  await staleRun;
  const main = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.equal(main.published_at, p3.published_at, 'P3 stands');
  assert.ok(shared.entries.has(SITE + stale.entry.url), 'the bundle P3 lists is saved (' + first + ')');
});

test('F16: under Web Locks, superseded and withdrawn bundles are removed', async () => {
  const newer = publication('2026-11-27T09:23:00Z', 'b'), rolledBack = publication('2026-11-27T08:23:00Z', 'a');
  const shared = store();
  await client(shared, newer.manifest).commitNow(newer.manifest, 'gold', newer.entry, newer.loaded, true);
  assert.equal(await client(shared, rolledBack.manifest).commitNow(rolledBack.manifest, 'gold', rolledBack.entry, rolledBack.loaded, true), true);
  assert.ok(shared.entries.has(SITE + rolledBack.entry.url), 'the rolled-back bundle is saved');
  assert.ok(!shared.entries.has(SITE + newer.entry.url), 'the withdrawn bundle is removed');
  const next = publication('2026-11-27T10:23:00Z', 'c');
  assert.equal(await client(shared, next.manifest).commitNow(next.manifest, 'gold', next.entry, next.loaded, true), true);
  assert.ok(!shared.entries.has(SITE + rolledBack.entry.url), 'the older bundle is pruned by the newer save');
});

const standing = shared => JSON.parse(shared.entries.get(SITE + 'manifest.json')).published_at;
const at = time => new Date('2026-11-27T' + time + ':00Z').toUTCString();
const loadedAt = (tab, value, time) => { tab.noteServed(value.manifest, new Response('', {headers: {Date: at(time)}})); return tab; };
const commit = (tab, value, locked) => tab.commitNow(value.manifest, 'gold', value.entry, value.loaded, locked);

// The worker's own offline answer for the manifest, from the same store.
async function offlineManifest(shared, match = null) {
  const SW = fs.readFileSync(path.join(__dirname, '..', 'sw.js'), 'utf8'), listeners = {};
  const cache = await shared.caches.open(), key = value => String(value.url || value);
  const data = {...cache, match: async value => (await cache.match(key(value)))};
  const self = {location: {href: SITE + 'sw.js'}, addEventListener: (type, fn) => { listeners[type] = fn; }, clients: {claim: async () => {}}};
  vm.runInNewContext(SW, {self, caches: {open: async () => data, match: async value => { if (match) await match(); return data.match(value); }, keys: async () => [], delete: async () => true},
    fetch: async () => { throw new Error('offline'); }, crypto: require('node:crypto').webcrypto, TextDecoder, URL, Request, Response, Headers, console});
  let reply; listeners.fetch({request: new Request(SITE + 'manifest.json'), respondWith: value => { reply = value; }, waitUntil() {}});
  return (await reply).json();
}
const offlineWorker = async (shared, match = null) => (await offlineManifest(shared, match)).published_at;

test('F16: a paused rollback never undoes what the site was seen serving after its live check', async () => {
  // Codex verify of #241 at 3c4d452 (VERIFY-7 h): B, rolled back from C, passed both live checks and paused before it
  // listed the copies; the site then served A (a second rollback) or C again, and that was saved. B resumed, removed
  // the later save's copy because it covered B, and stood although the site no longer served it.
  const A = publication('2026-11-27T08:23:00Z', 'a'), B = publication('2026-11-27T09:23:00Z', 'b'), C = publication('2026-11-27T10:23:00Z', 'c');
  for (const later of [A, C]) for (let pause = 1; pause <= 7; pause++) {
    const shared = store(), name = (later === A ? 'second rollback' : 'release served again') + ', paused at listing ' + pause;
    await commit(loadedAt(client(shared, C.manifest, null, {served: at('10:25')}), C, '10:25'), C);
    let site = B.manifest, time = at('10:30'), listings = 0, reached, go;
    const held = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
    const paused = loadedAt(client(shared, () => site, null, {served: () => time,
      beforeKeys: async () => { if (++listings === pause) { reached(); await resume; } }}), B, '10:29');
    const run = commit(paused, B);
    await Promise.race([held, run]);
    site = later.manifest; time = at('10:40');
    assert.equal(await commit(loadedAt(client(shared, () => site, null, {served: () => time}), later, '10:40'), later), true, name);
    go();
    await run;
    assert.equal(standing(shared), later.manifest.published_at, name);
    assert.equal(await offlineWorker(shared), later.manifest.published_at, name + ', offline worker');
    assert.ok(shared.entries.has(SITE + later.entry.url), name + ', bundle saved');
    // A later genuine move back to B, seen by the site, still stands.
    site = B.manifest; time = at('10:50');
    assert.equal(await commit(loadedAt(client(shared, () => site, null, {served: () => time}), B, '10:50'), B), true, name);
    assert.equal(standing(shared), B.manifest.published_at, name + ', then B served again');
  }
});

test('F16: the worker serves the manifest it settled on, not a main copy written meanwhile', async () => {
  // VERIFY-7 h: the worker settled on the rollback, then read the main copy again; a stale write in between was served.
  const A = publication('2026-11-27T08:23:00Z', 'a'), B = publication('2026-11-27T09:23:00Z', 'b'), shared = store();
  await commit(client(shared, B.manifest), B);
  await commit(client(shared, A.manifest), A);
  const served = await offlineWorker(shared, async () => { shared.entries.set(SITE + 'manifest.json', JSON.stringify(B.manifest)); });
  assert.equal(served, A.manifest.published_at);
});

test('F16: re-saves of one publication leave one copy', async () => {
  const A = publication('2026-11-27T08:23:00Z', 'a'), shared = store();
  for (const time of ['08:30', '08:40', '08:50']) await commit(loadedAt(client(shared, A.manifest), A, time), A);
  assert.equal([...shared.entries.keys()].filter(url => url.includes('/saved-manifests/')).length, 1);
});

test('F16: with Web Locks, commitPublication runs under the shared lock as a locked commit', async () => {
  // Muse review of #241 at 3c4d452: the tests passed `locked` by hand, so nothing covered the branch the page uses.
  const older = publication('2026-11-27T08:23:00Z', 'a'), newer = publication('2026-11-27T09:23:00Z', 'b');
  for (const locks of [true, false]) {
    const shared = store(), tab = client(shared, newer.manifest), names = [];
    if (locks) tab.navigator.locks = {request: async (name, run) => { names.push(name); return run(); }};
    for (const value of [older, newer]) await tab.commitPublication(value.manifest, 'gold', value.entry, value.loaded);
    assert.deepEqual(names, locks ? ['predecessor-offline-commit', 'predecessor-offline-commit'] : []);
    assert.equal(tab.site.offlineProblem, null);
    assert.equal(standing(shared), newer.manifest.published_at);
    assert.equal(shared.entries.has(SITE + older.entry.url), !locks, 'only a locked commit removes the older bundle');
  }
});

test('F16: without Web Locks, commitPublication itself runs one commit at a time', async () => {
  // Muse review of #241 at 7089622: the earlier test called serialCommit directly, not the path the page uses.
  const first = publication('2026-11-27T08:23:00Z', 'a'), second = publication('2026-11-27T09:23:00Z', 'b'), shared = store(), writes = [];
  let reached, go;
  const held = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
  const tab = client(shared, second.manifest, async url => { writes.push(url); if (writes.length === 1) { reached(); await resume; } });
  const save = value => tab.commitPublication(value.manifest, 'gold', value.entry, value.loaded);
  const runs = [save(first), save(second)];
  await held;
  for (let turn = 0; turn < 20; turn++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(writes.length, 1, 'the second commit waits while the first is held');
  go();
  await Promise.all(runs);
  assert.equal(standing(shared), second.manifest.published_at);
});

// Two ranks in one release. What a saved manifest opens for each rank: its bundle address, checksum and own date.
const opens = (manifest, rank) => { const {url, sha256, generated_at} = manifest.cohorts[rank]; return {url, sha256, generated_at}; };
function release(stamp, gold, silver, core = false) {
  const cohorts = Object.fromEntries([['gold', gold], ['silver', silver]].map(([rank, c]) => [rank, {status: 'available', sha256: sha(c),
    url: 'bundles/' + rank + '-' + sha(c) + '.json', generated_at: stamp, ...(core ? {projection: {core: {sha256: sha(c), url: 'bundles/' + rank + '-core-' + sha(c) + '.json'}}} : {})}]));
  return {manifest: {published_at: stamp, cohorts}};
}
function saveRank(tab, value, rank) {
  const entry = value.manifest.cohorts[rank], url = entry.projection?.core?.url || entry.url;
  tab.S.bracket = rank;
  tab.publicationBytes = (listed, address) => address === listed.url || address === listed.projection?.core?.url;
  return tab.commitPublication(value.manifest, rank, entry, {url, bytes: JSON.stringify({generated_at: entry.generated_at})});
}
// Holds the tab at its nth listing (or its nth write) until go() is called.
function pause(at, kind) {
  let reached, go, count = 0;
  const held = new Promise(resolve => { reached = resolve; }), resume = new Promise(resolve => { go = resolve; });
  const stop = async () => { if (++count === at) { reached(); await resume; } };
  return {held, go: () => go(), beforePut: kind === 'write' ? stop : null, options: kind === 'listing' ? {beforeKeys: stop} : {}};
}

test('F16: a stale fallback never displaces a rank another tab saved, wherever the first tab paused', async () => {
  // Codex verify of #241 at 9a26017 (VERIFY-8): both ranks changed in one release. The Silver tab had already chosen
  // the older Gold as the only saved one when another tab saved the new Gold, and finishing last it put the older
  // Gold back. Every pause of either tab, with a later or an equal time, must end with both new ranks.
  let paused = 0;
  for (const core of [false, true]) for (const [first, second] of [['silver', 'gold'], ['gold', 'silver']])
    for (const kind of ['listing', 'write']) for (const secondSeen of ['10:30', '10:40']) for (let at = 1; at <= 30; at++) {
      const old = release('2026-11-27T08:23:00Z', 'a', 'b', core), fresh = release('2026-11-27T10:23:00Z', 'c', 'd', core), shared = store();
      const before = loadedAt(client(shared, old.manifest), old, '08:35');
      for (const rank of ['gold', 'silver']) await saveRank(before, old, rank);
      const hold = pause(at, kind), one = loadedAt(client(shared, fresh.manifest, hold.beforePut, hold.options), fresh, '10:30');
      const run = saveRank(one, fresh, first);
      if (await Promise.race([hold.held.then(() => false), run.then(() => true)])) break;   // fewer pauses than this
      paused++;
      const two = loadedAt(client(shared, fresh.manifest), fresh, secondSeen);
      await saveRank(two, fresh, second);
      hold.go();
      await run;
      assert.deepEqual([one.site.offlineProblem, two.site.offlineProblem], [null, null]);
      const where = [core ? 'core' : 'full', first, kind, at, secondSeen].join(' ');
      const main = JSON.parse(shared.entries.get(SITE + 'manifest.json')), named = [...shared.entries.keys()].filter(url => url.includes('/saved-manifests/2026-11-27T10-23-00Z'))
        .map(url => JSON.parse(shared.entries.get(url)));
      const offline = [await offlineManifest(shared), await offlineManifest(shared)];
      for (const rank of ['gold', 'silver']) for (const manifest of [main, ...offline, ...named]) {
        assert.equal(manifest.published_at, fresh.manifest.published_at, where);
        assert.deepEqual(opens(manifest, rank), opens(fresh.manifest, rank), where + ': ' + rank);
        assert.equal(manifest.cohorts[rank].saved_copy, undefined, where);
      }
    }
  assert.ok(paused >= 60, 'the pauses were reached: ' + paused);
});

test('F16: a rank saved after its older copy was described opens the published bundle offline', async () => {
  // The worker alone corrects it too: a tab may be closed before it looks at the store again.
  const old = release('2026-11-27T08:23:00Z', 'a', 'b'), fresh = release('2026-11-27T10:23:00Z', 'c', 'd'), shared = store();
  for (const rank of ['gold', 'silver']) await saveRank(loadedAt(client(shared, old.manifest), old, '08:35'), old, rank);
  await saveRank(loadedAt(client(shared, fresh.manifest), fresh, '10:30'), fresh, 'silver');
  const main = JSON.parse(shared.entries.get(SITE + 'manifest.json'));
  assert.deepEqual(opens(main, 'gold'), opens(old.manifest, 'gold'), 'only the older Gold is saved, with its own date');
  assert.equal(main.cohorts.gold.saved_copy, true);
  assert.deepEqual(main.cohorts.gold.published_entry, fresh.manifest.cohorts.gold);
  shared.entries.set(SITE + fresh.manifest.cohorts.gold.url, '{}');
  assert.deepEqual((await offlineManifest(shared)).cohorts.gold, fresh.manifest.cohorts.gold);
});

test('F16: when the published bundle was never saved, the newest saved one of that rank is described', async () => {
  // Three releases without Web Locks: Gold is saved from the first two, Silver alone from the third.
  const releases = [release('2026-11-27T08:23:00Z', 'a', 'b'), release('2026-11-27T09:23:00Z', 'c', 'd'), release('2026-11-27T10:23:00Z', 'e', 'f')], shared = store();
  for (const [index, time] of [[0, '08:35'], [1, '09:35']]) await saveRank(loadedAt(client(shared, releases[index].manifest), releases[index], time), releases[index], 'gold');
  await saveRank(loadedAt(client(shared, releases[2].manifest), releases[2], '10:35'), releases[2], 'silver');
  const offline = await offlineManifest(shared);
  assert.deepEqual(opens(offline, 'gold'), opens(releases[1].manifest, 'gold'));
  assert.deepEqual(opens(offline, 'silver'), opens(releases[2].manifest, 'silver'));
});

/* Codex verify of PR #241 at a52a9b1 (VERIFY-10): two releases at once. A tab opened before the update still runs the
   earlier release's saving code against the same store. It finishes its delayed save after the new release saved a
   newer publication: it writes its older manifest over the main copy and removes the newer core, and the rank then
   did not open offline at all. Its code cannot be changed any more, so the core it left must open instead. */
function core(stamp, c, rank = 'gold') {
  const entry = {status: 'available', sha256: sha(c), url: 'bundles/' + rank + '-' + sha(c) + '.json', generated_at: stamp,
    projection: {core: {sha256: sha(c), url: 'bundles/' + rank + '-core-' + sha(c) + '.json'}}};
  return {entry, loaded: {url: entry.projection.core.url, bytes: '{"core":"' + c + '"}'}};
}
const site2 = (stamp, golds, silvers) => ({manifest: {published_at: stamp, cohorts: {gold: golds.entry, silver: silvers.entry}}, gold: golds, silver: silvers});
const save = (tab, value, rank = 'gold', locked = true) => tab.commitNow(value.manifest, rank, value[rank].entry, value[rank].loaded, locked);
const coreSaved = (shared, entry) => shared.entries.has(SITE + entry.projection.core.url);

function earlierTabSavesLate() {
  const older = site2('2026-11-27T08:23:00Z', core('2026-11-27T08:00:00Z', 'a'), core('2026-11-27T08:00:00Z', '1', 'silver'));
  const newer = site2('2026-11-27T09:23:00Z', core('2026-11-27T09:00:00Z', 'b'), core('2026-11-27T09:00:00Z', '2', 'silver'));
  const shared = store(), page = () => client(shared, newer.manifest), old = client(shared, newer.manifest, null, {code: EARLIER});
  return {older, newer, shared, page, late: async () => {
    assert.equal(await save(old, older), true);
    assert.ok(!coreSaved(shared, newer.gold.entry) && coreSaved(shared, older.gold.entry), 'the earlier release removed the newer core');
  }};
}

test('F16: after an earlier release saves late, the rank it left still opens offline, under its own dates', async () => {
  for (const locked of [true, false]) {
    const {older, newer, shared, page, late} = earlierTabSavesLate();
    await save(page(), newer, 'gold', locked); await save(page(), newer, 'silver', locked);
    await late();
    for (let launch = 1; launch <= 2; launch++) {   // the first answer rewrites the main copy, so the second is checked too
      const served = await offlineManifest(shared), gold = served.cohorts.gold;
      assert.equal(served.published_at, newer.manifest.published_at, 'the newer publication stands');
      assert.ok(coreSaved(shared, gold), 'launch ' + launch + ': the listed core is saved');
      assert.deepEqual([gold.generated_at, gold.saved_copy, gold.published_entry], [older.gold.entry.generated_at, true, newer.gold.entry]);
      assert.deepEqual(served.cohorts.silver, newer.silver.entry, 'a rank it did not touch is served as published');
    }
    // The next online visit saves the newer core again and drops the older one.
    assert.equal(await save(page(), newer), true);
    const repaired = await offlineManifest(shared);
    assert.deepEqual(repaired.cohorts.gold, newer.gold.entry);
    assert.ok(coreSaved(shared, newer.gold.entry) && !coreSaved(shared, older.gold.entry));
  }
});

test('F16: a save of another rank keeps the rank an earlier release left', async () => {
  for (const locked of [true, false]) {
    const {older, newer, shared, page, late} = earlierTabSavesLate();
    await save(page(), newer, 'gold', locked);
    await late();
    assert.equal(await save(page(), newer, 'silver', locked), true);
    const gold = (await offlineManifest(shared)).cohorts.gold;
    assert.ok(coreSaved(shared, gold));
    assert.deepEqual([gold.generated_at, gold.saved_copy, gold.published_entry], [older.gold.entry.generated_at, true, newer.gold.entry]);
  }
});

test('F16: a manifest that a saved rollback withdrew never supplies a bundle to the worker', async () => {
  const {older, newer, shared} = earlierTabSavesLate();
  await save(client(shared, newer.manifest), newer, 'gold', false);
  assert.equal(await save(client(shared, older.manifest), older, 'gold', false), true);   // the site rolled back
  shared.entries.delete(SITE + older.gold.entry.projection.core.url);
  shared.entries.set(SITE + 'manifest.json', JSON.stringify(newer.manifest));   // a tab of the earlier release still held the withdrawn one
  const served = await offlineManifest(shared);
  assert.equal(served.published_at, older.manifest.published_at);
  assert.deepEqual(served.cohorts.gold, older.gold.entry, 'the withdrawn publication is not shown as this rank');
});
