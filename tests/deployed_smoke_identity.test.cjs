'use strict';
// Audit #239 F17 (PRED-M12): the deployed smoke's browser step checks the expected publication itself and reports a
// superseded deployment instead of attributing the result to the triggering run.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { evaluatePublicationIdentity, applyPublicationIdentity, buildSmokeReport, runDeployedSmoke } = require('./browser_deployed_smoke.cjs');

const EXPECTED = { expectedRunId: '9001', expectedPublishedAt: '2026-11-27T08:23:10+00:00' };
const SAME = { run_id: 9001, published_at: '2026-11-27T08:23:10+00:00', app: { version: '2.59.0' } };
const LATER = { run_id: 9002, published_at: '2026-11-27T09:23:05+00:00', app: { version: '2.59.0' } };

function passingReport() {
  const { REQUIRED_CHECK_IDS: ids } = require('./browser_deployed_smoke.cjs');
  return buildSmokeReport({ siteUrl: 'https://example.test/', checks: ids.map(id => ({ id, status: 'pass', passed: true, reason: 'ok' })),
    version: {}, headSha: 'abc', deployFinishedAt: '2026-11-27T08:24:00Z' });
}

test('the expected publication served before and after the browser run verifies', () => {
  const result = evaluatePublicationIdentity({ ...EXPECTED, before: SAME, after: SAME });
  assert.equal(result.superseded, false);
  assert.deepEqual(result.expected, { run_id: '9001', published_at: '2026-11-27T08:23:10+00:00' });
});

test('a later publication with the same app version is reported as superseded, not verified', () => {
  for (const [before, after] of [[LATER, LATER], [SAME, LATER], [LATER, SAME]]) {
    const result = evaluatePublicationIdentity({ ...EXPECTED, before, after });
    assert.equal(result.superseded, true);
    assert.match(result.reason, /^Superseded deployment: expected run 9001/);
    assert.match(result.reason, /run 9002/);
  }
});

test('an unreadable manifest is not the expected publication', () => {
  assert.equal(evaluatePublicationIdentity({ ...EXPECTED, before: null, after: SAME }).superseded, true);
});

test('half an expected identity is refused', () => {
  assert.equal(evaluatePublicationIdentity({ expectedRunId: '9001', before: SAME, after: SAME }).superseded, true);
});

test('a manual run with no expected publication records what was served and keeps its result', () => {
  const result = evaluatePublicationIdentity({ before: LATER, after: LATER });
  assert.equal(result.superseded, false);
  assert.equal(result.served.after.run_id, '9002');
  const report = applyPublicationIdentity(passingReport(), result);
  assert.equal(report.status, 'pass');
  assert.equal(report.passed, true);
});

test('a superseded publication turns a passing report into status "superseded" that does not pass', () => {
  const report = applyPublicationIdentity(passingReport(), evaluatePublicationIdentity({ ...EXPECTED, before: LATER, after: LATER }));
  assert.equal(report.status, 'superseded');
  assert.equal(report.passed, false);
  assert.match(report.reason, /does not verify the triggering deployment/);
  assert.equal(report.deployment.head_sha, 'abc');
});

test('a stale manifest served to the browser is superseded even when the probes see the expected one', () => {
  // Codex review of PR #243: both probes come from Node; the page's own manifest must be checked too.
  const result = evaluatePublicationIdentity({ ...EXPECTED, before: SAME, after: SAME, browser: [{ run_id: 9000, published_at: '2026-11-27T07:23:01+00:00' }] });
  assert.equal(result.superseded, true);
  assert.match(result.reason, /in the browser check the site served run 9000/);
});

test('the browser seeing the expected manifest verifies; seeing none does not', () => {
  assert.equal(evaluatePublicationIdentity({ ...EXPECTED, before: SAME, after: SAME, browser: [SAME, SAME] }).superseded, false);
  const none = evaluatePublicationIdentity({ ...EXPECTED, before: SAME, after: SAME, browser: [] });
  assert.equal(none.superseded, true);
  assert.match(none.reason, /page loaded no manifest\.json/);
});

test('the workflow gives the browser step the expected publication', () => {
  const yml = fs.readFileSync(path.join(__dirname, '..', '.github', 'workflows', 'deployed-smoke.yml'), 'utf8');
  const browserStep = yml.slice(yml.indexOf('- name: Check the deployed site in a browser'), yml.indexOf('- name: Keep the deployed smoke report'));
  assert.match(browserStep, /EXPECTED_RUN_ID: \$\{\{ needs\.gate\.outputs\.expected_run_id \}\}/);
  assert.match(browserStep, /EXPECTED_PUBLISHED_AT: \$\{\{ needs\.gate\.outputs\.expected_published_at \}\}/);
});

// The whole browser step against a stand-in browser: `probes` are the manifests Node reads before and after the run, and
// `page` the bodies the page receives (a promise may stay open). `crash` is the page call that throws.
async function smoke({ probes, page = [SAME], crash = null, expected = EXPECTED }) {
  const qaDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pred-smoke-identity-'));
  const readings = [...probes];
  const step = (name, fn = async () => undefined) => async (...args) => {
    if (crash === name) throw new Error('Synthetic ' + name + ' failure');
    return fn(...args);
  };
  const listeners = [];
  const site = 'http://127.0.0.1:1/';
  const send = () => page.forEach(body => listeners.forEach(fn => fn({
    url: () => site + 'manifest.json', status: () => 200, request: () => ({ resourceType: () => 'fetch' }),
    text: async () => (body instanceof Promise ? body : JSON.stringify(body)) })));
  const browserType = { launch: step('launch', async () => ({
    newContext: async () => ({
      on: (event, fn) => { if (event === 'response') listeners.push(fn); },
      newPage: async () => ({
        on: () => {}, setViewportSize: async () => {}, evaluate: async () => ({}), waitForFunction: async () => {},
        goto: async () => { send(); if (crash === 'goto') throw new Error('Synthetic goto failure'); return { status: () => 404 }; },
        screenshot: step('screenshot')
      }),
      close: async () => {}
    }),
    close: async () => {}
  })) };
  const fetchFn = async url => {
    if (url.includes('sw.js')) return { status: 200, text: "const SHELL_CACHE = 'predecessor-meta-shell-v2-59-0';" };
    const body = readings.shift();
    if (!body) throw new Error('Synthetic outage');
    return { status: 200, text: JSON.stringify(body) };
  };
  let thrown = null;
  try {
    await runDeployedSmoke({ siteUrl: site, qaDir, browserType, fetchFn, ...expected });
  } catch (error) {
    thrown = error;
  }
  const report = JSON.parse(fs.readFileSync(path.join(qaDir, 'deployed-smoke.json'), 'utf8'));
  fs.rmSync(qaDir, { recursive: true, force: true });
  assert.equal(report.passed, false);
  return { report, thrown };
}

test('the browser step itself compares all three readings with the expected publication', async () => {
  const same = await smoke({ probes: [SAME, SAME] });
  assert.equal(same.report.publication.superseded, false);
  assert.deepEqual(same.report.publication.served.browser, [{ run_id: '9001', published_at: SAME.published_at }]);
  for (const [probes, page] of [[[LATER, SAME], [SAME]], [[SAME, LATER], [SAME]], [[SAME, SAME], [LATER]]]) {
    assert.equal((await smoke({ probes, page })).report.status, 'superseded');
  }
});

test('a crash after another publication was seen is superseded, and still fails the run', async () => {
  // Codex verify of PR #285 at fcaa2d5: a navigation or screenshot failure was reported against the triggering deployment.
  for (const crash of ['launch', 'goto', 'screenshot']) {
    for (const [probes, page] of [[[LATER, LATER], [SAME]], [[SAME, LATER], [SAME]], [[LATER, null], [SAME]]]) {
      const { report, thrown } = await smoke({ probes, page, crash });
      assert.match(thrown.message, new RegExp('Synthetic ' + crash));
      assert.equal(report.status, 'superseded', crash);
      assert.match(report.reason, /run 9002/);
      assert.match(report.error, new RegExp('Synthetic ' + crash));
    }
  }
  const inPage = await smoke({ probes: [SAME, SAME], page: [LATER], crash: 'screenshot' });
  assert.equal(inPage.report.status, 'superseded');
});

test('a crash with no other publication seen stays an error and names what was served', async () => {
  for (const probes of [[SAME, SAME], [SAME, null], [null, null]]) {
    const { report } = await smoke({ probes, crash: 'goto' });
    assert.equal(report.status, 'error');
    assert.match(report.reason, /Synthetic/);
    assert.equal(report.publication.superseded, false);
    assert.equal(report.publication.expected.run_id, '9001');
  }
  const manual = await smoke({ probes: [LATER, LATER], crash: 'goto', expected: {} });
  assert.equal(manual.report.status, 'error');
  assert.equal(manual.report.publication.served.after.run_id, '9002');
});

test('a manifest body the crashed browser never delivers does not hold up the report', async () => {
  const { report } = await smoke({ probes: [SAME, LATER], page: [new Promise(() => {})], crash: 'screenshot' });
  assert.equal(report.status, 'superseded');
});
