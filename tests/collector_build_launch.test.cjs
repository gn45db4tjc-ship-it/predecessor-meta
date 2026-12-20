'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {launchBrowser} = require('./browser_collector_build.cjs');

// Exercise launch selection without installing Playwright or opening a browser.
function launch(env) {
  const engine = name => ({launch: (options = {}) => ({name, options})});
  return launchBrowser({chromium: engine('chromium'), webkit: engine('webkit'), firefox: engine('firefox')}, env);
}

test('collector preview uses an installed Chromium channel when browser downloads are skipped', () => {
  assert.deepEqual(launch({PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: '1'}),
    {name: 'chromium', options: {channel: 'msedge'}});
  assert.deepEqual(launch({CI: 'true'}), {name: 'chromium', options: {channel: 'chrome'}});
});

test('collector preview honors the configured channel and prefers an explicit executable', () => {
  assert.deepEqual(launch({BROWSER_ENGINE: 'edge', CI: 'true'}),
    {name: 'chromium', options: {channel: 'msedge'}});
  const env = {BROWSER_ENGINE: 'chromium', BROWSER_CHANNEL: 'chrome-beta'};
  assert.deepEqual(launch(env), {name: 'chromium', options: {channel: 'chrome-beta'}});
  assert.deepEqual(launch({...env, BROWSER_EXECUTABLE: 'fixture-browser'}),
    {name: 'chromium', options: {executablePath: 'fixture-browser'}});
});

test('collector preview uses the requested engine without passing a Chromium channel', () => {
  for (const name of ['webkit', 'firefox']) {
    assert.deepEqual(launch({BROWSER_ENGINE: name, BROWSER_CHANNEL: 'msedge'}), {name, options: {}});
  }
  assert.throws(() => launch({BROWSER_ENGINE: 'unknown'}), /Unknown BROWSER_ENGINE/);
});
