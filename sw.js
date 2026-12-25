'use strict';
// Two caches with different lifetimes.
//   SHELL_CACHE is release-specific: the page and its icons. Old shells are deleted on activation.
//   DATA_CACHE is permanent: the manifest and the rank bundles saved for offline use. It survives every
//   release. This worker never writes network responses into it. The page stores a bundle there only
//   after verifying its checksum and structure (static_client.js, commitPublication), so an unverified
//   or malformed response can never replace a verified bracket.
// Both names keep the 'predecessor-meta-' prefix on purpose: if the website is rolled back to 2.24 or earlier,
// that release's worker deletes them on activation and starts saving afresh, instead of serving a frozen copy.
const SHELL_CACHE = 'predecessor-meta-shell-v2-59-0';
const DATA_CACHE = 'predecessor-meta-data-v1';
const LEGACY = /^predecessor-meta-v\d+-\d+$/;   // releases up to 2.24 kept shell and data together in one cache
const ROOT = new URL('./', self.location.href);
// The interface fonts (2.49.0) are part of the shell, so an offline copy draws the same type.
const FONTS = ['barlow-400', 'barlow-600', 'barlow-700', 'saira-condensed-700', 'saira-condensed-800'].map(name => 'assets/fonts/' + name + '.woff2');
const SHELL = ['./', 'app.webmanifest', 'assets/app-icon-192.png', 'assets/app-icon-512.png', ...FONTS];
const BUNDLE = /\/bundles\/(bronze|silver|gold|platinum|diamond|master|paragon)-([a-f0-9]{64})\.json$/;
// A rank's compact core and its evidence annexes (2.27.0). Like bundles they are data: stored by the page only.
const PART = /\/bundles\/(bronze|silver|gold|platinum|diamond|master|paragon)-(core|guide|catalog|history|shared|hero-[a-z0-9-]+)-([a-f0-9]{64})\.json$/;
const CORE = /\/bundles\/(bronze|silver|gold|platinum|diamond|master|paragon)-core-([a-f0-9]{64})\.json$/;

// PRED-M11 (Codex verify of PR #241, F15): the app document is saved at install only when it is the app. A
// maintenance or error page served with HTTP 200 fails the install, so this release's worker is not activated and
// the previous one, with its good shell, stays in charge until a later visit installs it again.
self.addEventListener('install', event => {
  event.waitUntil(caches.open(SHELL_CACHE).then(async cache => {
    const root = new URL('./', ROOT).href;
    const response = await fetch(new Request(root, {cache: 'no-store'}));
    const text = response.ok ? await response.text() : '';
    if (!response.ok || !appDocument(text, response)) throw new Error('Install stopped: the page is not the app document.');
    // Every file is read and checked before any is saved: an icon or font answered with an HTML page is not that file.
    const files = await Promise.all(SHELL.filter(entry => entry !== './').map(async entry => {
      const url = new URL(entry, ROOT).href, asset = await fetch(new Request(url, {cache: 'no-store'}));
      if (!asset.ok || htmlAnswer(asset)) throw new Error('Install stopped: ' + entry + ' was not served.');
      // The body is read here: unread answers hold the browser's few connections and the install would never finish.
      return [url, new Response(await asset.arrayBuffer(), {status: asset.status, statusText: asset.statusText, headers: asset.headers})];
    }));
    await cache.put(root, new Response(text, {status: response.status, statusText: response.statusText, headers: response.headers}));
    for (const [url, asset] of files) await cache.put(url, asset);
  }));
  self.skipWaiting();
});

async function sha256(buffer) {
  const subtle = typeof crypto !== 'undefined' && crypto.subtle;
  if (!subtle) return null;
  return Array.from(new Uint8Array(await subtle.digest('SHA-256', buffer)), b => b.toString(16).padStart(2, '0')).join('');
}

// One-time move of the brackets an older release saved. A bundle is kept only if its bytes still match
// the checksum in its own name; a bracket the page has already saved again is never overwritten.
async function migrateLegacy(name) {
  const old = await caches.open(name), data = await caches.open(DATA_CACHE);
  // A rank the page already saved, as a full bundle or as a compact core (2.27.0), is never overwritten.
  const have = new Set((await data.keys()).map(key => { const p = new URL(key.url).pathname; return (p.match(BUNDLE) || p.match(CORE) || [])[1]; }).filter(Boolean));
  for (const key of await old.keys()) {
    const match = new URL(key.url).pathname.match(BUNDLE);
    if (!match || have.has(match[1])) continue;
    const response = await old.match(key);
    if (!response) continue;
    const bytes = await response.arrayBuffer();
    if (await sha256(bytes) !== match[2]) continue;
    let bundle; try { bundle = JSON.parse(new TextDecoder().decode(bytes)); } catch { continue; }
    if (bundle?.bracket?.segment !== match[1]) continue;
    await data.put(key.url, new Response(bytes, {headers: {'Content-Type': 'application/json'}}));
    have.add(match[1]);
  }
  const manifestURL = new URL('manifest.json', ROOT).href, legacy = await old.match(manifestURL);
  let reference = null; try { reference = legacy ? await legacy.json() : null; } catch { reference = null; }
  if (reference && !await data.match(manifestURL)) await data.put(manifestURL, new Response(JSON.stringify(reference), {headers: {'Content-Type': 'application/json'}}));
  await reconcileManifest(data, reference);
}

// The page saves each publication's manifest once under its own name as well (static_client.js, MANIFEST_COPIES).
// Two tabs without Web Locks can leave an older publication in the main copy if one stopped mid-save; the newest
// named copy is then put back as the main copy before anything is served (Muse review of PR #241). Returns it with the
// earlier saved publications (`older`), which may describe files the standing one lacks; reconcileManifest writes once.
const MANIFEST_COPY = /\/saved-manifests\/[0-9A-Za-z-]+\.json$/;
async function adoptNewestCopy(data, manifestURL) {
  const read = async url => { try { return (await (await data.match(url))?.json()) ?? null; } catch { return null; } };
  const when = value => Date.parse(value?.published_at);
  // The same order as static_client.js standsOver: the later publication, except that a saved rollback stands over
  // every publication it withdrew (saved_rollback.withdrawn and anything between), and of two saves of the same
  // publication the one that withdrew more stands (Codex verify of PR #241, VERIFY-4 h). Where both saves know when
  // the site was last seen serving them (saved_seen), the later one stands (VERIFY-7 h).
  const withdrew = (a, b) => { const w = Date.parse(a?.saved_rollback?.withdrawn); return Number.isFinite(w) && when(a) < when(b) && when(b) <= w; };
  const mark = value => { const w = Date.parse(value?.saved_rollback?.withdrawn); return Number.isFinite(w) ? w : -Infinity; };
  const seen = value => { const at = Date.parse(value?.saved_seen); return Number.isFinite(at) ? at : NaN; };
  const standsOver = (a, b) => !!a && Number.isFinite(when(a)) && (!b || !Number.isFinite(when(b))
    || (when(a) === when(b) ? mark(a) > mark(b) || (mark(a) === mark(b) && seen(a) > seen(b))
      : seen(a) > seen(b) || (!(seen(a) < seen(b)) && (withdrew(a, b) || (!withdrew(b, a) && when(a) > when(b))))));
  // As static_client.js placed: a copy without a readable date or with damaged ranks counts as absent.
  const placed = value => value && Number.isFinite(when(value)) && value.cohorts && typeof value.cohorts === 'object' && !Array.isArray(value.cohorts)
    && Object.values(value.cohorts).every(entry => entry && typeof entry === 'object') ? value : null;
  const main = await read(manifestURL), all = [placed(main)].filter(Boolean);
  let newest = placed(main);
  for (const key of await data.keys()) {
    if (!MANIFEST_COPY.test(new URL(key.url).pathname)) continue;
    const copy = placed(await read(key.url));
    if (copy) all.push(copy);
    if (standsOver(copy, newest)) newest = copy;
  }
  // As static_client.js settle: a publication that an earlier one withdrew never supplies a file.
  const older = all.filter(copy => copy !== newest && when(copy) <= when(newest) && !all.some(earlier => when(earlier) < when(copy) && standsOver(earlier, copy)));
  return {manifest: newest || main, older, moved: !!newest && newest !== main};
}

// The saved manifest must describe the bundles that are actually saved, each with its own checksum and
// dates. An entry is rewritten only when its bundle is not saved but another bundle for that bracket is.
// Returns the manifest that stands, so the caller serves exactly that one: a page's write to the main copy can land
// between this and a second read of it (Codex verify of PR #241, VERIFY-7 h).
async function reconcileManifest(data, reference) {
  const manifestURL = new URL('manifest.json', ROOT).href;
  const {manifest, older, moved} = await adoptNewestCopy(data, manifestURL);
  if (!manifest) return null;
  const urls = (await data.keys()).map(key => key.url);
  let changed = moved;
  for (const [bracket, entry] of Object.entries(manifest.cohorts || {})) {
    const held = value => value?.status === 'available' && typeof value.url === 'string' && (urls.includes(new URL(value.url, ROOT).href) || (!!value.projection?.core?.url && urls.includes(new URL(value.projection.core.url, ROOT).href)));
    // The published bundle was saved after this fallback was written: open that one (VERIFY-8; static_client.js describe).
    const published = entry?.published_entry || entry;
    if (published !== entry && held(published)) { manifest.cohorts[bracket] = published; changed = true; continue; }
    if (held(entry)) continue;
    // A tab still running an earlier release knows nothing of the named copies: saving late, it writes its own older
    // manifest over the main copy and removes the newer bundle (Codex verify of PR #241 at a52a9b1). The bundle it left
    // is then the one that opens, under its own dates and marked as a saved copy.
    const earlier = older.flatMap(copy => [copy.cohorts[bracket], copy.cohorts[bracket]?.published_entry]).filter(held)
      .reduce((best, value) => !best || Date.parse(value.generated_at) > Date.parse(best.generated_at) ? value : best, null);
    if (earlier) { const {published_entry, ...value} = earlier; manifest.cohorts[bracket] = {...value, saved_copy: true, published_entry: published}; changed = true; continue; }
    const url = urls.find(candidate => (new URL(candidate).pathname.match(BUNDLE) || [])[1] === bracket);
    if (!url) continue;   // nothing saved for this bracket: leave the entry as published
    const digest = new URL(url).pathname.match(BUNDLE)[2], known = reference?.cohorts?.[bracket];
    if (known?.status === 'available' && known.sha256 === digest) manifest.cohorts[bracket] = {...known, saved_copy: true, published_entry: published};
    else {
      let bundle; try { bundle = await (await data.match(url)).json(); } catch { continue; }
      // Its patch signature is unknown, so the page treats it as possibly out of date, never as current.
      manifest.cohorts[bracket] = {label: entry?.label, status: 'available', sha256: digest, url: 'bundles/' + bracket + '-' + digest + '.json', generated_at: bundle.generated_at,
        source_signature: 'unverified-saved-copy', saved_copy: true, published_entry: published,
        source_dates: Object.fromEntries(Object.entries(bundle.sources || {}).map(([k, v]) => [k, {status: v?.status, fetched_at: v?.fetched_at}]))};
    }
    changed = true;
  }
  if (changed) await data.put(manifestURL, new Response(JSON.stringify(manifest), {headers: {'Content-Type': 'application/json'}}));
  return manifest;
}

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    for (const key of keys.filter(key => LEGACY.test(key))) {
      // Delete a legacy cache only after its saved brackets have been moved. If the move fails, keep it.
      try { await migrateLegacy(key); await caches.delete(key); } catch (error) { console.warn('Saved brackets were left in place:', error); }
    }
    await Promise.all(keys.filter(key => key.startsWith('predecessor-meta-shell-') && key !== SHELL_CACHE).map(key => caches.delete(key)));
    await self.clients.claim();
  })());
});

function localRequest(request) {
  const url = new URL(request.url);
  return url.origin === ROOT.origin && url.pathname.startsWith(ROOT.pathname);
}

// 2.52.0: the response goes to the page at once; its copy is saved in the background, kept alive by the fetch
// event (keep). Awaiting the write first made a slow return visit wait for the whole page to be stored.
// PRED-M11 (audit #239 F15): a page answer replaces the offline app document only when it is the app: HTML that
// carries the published app's version marker. A maintenance or error page served with HTTP 200 is shown, never saved
// over the last good shell, so a later offline launch still opens the app with its verified data.
const APP_MARKER = /<meta name="predecessor-app-version" content="[^"]+">/;
const htmlAnswer = response => /text\/html/i.test(response.headers.get('Content-Type') || '');
function appDocument(text, response) {
  return /text\/html/i.test(response.headers.get('Content-Type') || 'text/html') && APP_MARKER.test(text);
}

function rememberShell(request, response, keep = null, document = false) {
  if (response.ok && (document || !htmlAnswer(response))) {   // no file outside the page itself is HTML
    const copy = response.clone();
    const save = (document
      ? copy.text().then(text => appDocument(text, copy)
        ? caches.open(SHELL_CACHE).then(cache => cache.put(request, new Response(text, {status: copy.status, statusText: copy.statusText, headers: copy.headers})))
        : console.warn('Shell copy not saved: the page is not the app document.'))
      : caches.open(SHELL_CACHE).then(cache => cache.put(request, copy))).catch(error => console.warn('Shell copy not saved:', error));
    if (keep) keep(save);
  }
  return response;
}

function offlineCopy(cached) {
  const headers = new Headers(cached.headers);
  headers.set('X-Predecessor-Cache', 'offline');
  return new Response(cached.body, {status: cached.status, statusText: cached.statusText, headers});
}

async function networkFirst(request, {data = false, fallback = null, keep = null} = {}) {
  let refused = null;   // the server answered, but not with the file (for example 404 after a redeploy)
  try {
    const response = await fetch(new Request(request, {cache: 'no-store'}));
    if (!response.ok) { refused = response; throw new Error('Publication unavailable'); }
    return data ? response : rememberShell(request, response, keep, true);   // data is stored by the page, after verification
  } catch (error) {
    // Before serving the saved manifest, make sure it describes bundles that are actually saved (a backstop for
    // browsers without Web Locks, where two tabs could commit at the same moment).
    if (data && new URL(request.url).pathname.endsWith('/manifest.json')) {
      try {
        const standing = await reconcileManifest(await caches.open(DATA_CACHE), null);
        if (standing) return offlineCopy(new Response(JSON.stringify(standing), {headers: {'Content-Type': 'application/json'}}));
      } catch (problem) { console.warn('Saved manifest left as is:', problem); }
    }
    const cached = await caches.match(request) || (fallback && await caches.match(fallback));
    if (cached) return offlineCopy(cached);
    if (data && refused) return refused;
    throw error;
  }
}

// A rank bundle or evidence file is named after the SHA-256 of its bytes, so a saved copy whose bytes still match
// its name is the file itself. It is served without a network round trip (2.37.1), online or offline, labelled
// 'saved'; the page verifies it again as it always does. A copy that no longer matches is deleted and the network
// is asked, as before. The manifest and the page stay network-first: they are what says whether anything changed.
async function savedImmutable(request) {
  const path = new URL(request.url).pathname, match = path.match(PART) || path.match(BUNDLE);
  if (!match) return null;
  const digest = match[match.length - 1], data = await caches.open(DATA_CACHE), cached = await data.match(request.url);
  if (!cached) return null;
  const bytes = await cached.arrayBuffer(), actual = await sha256(bytes);
  if (actual === digest) { const headers = new Headers(cached.headers); headers.set('X-Predecessor-Cache', 'saved'); return new Response(bytes, {status: 200, headers}); }
  if (actual) await data.delete(request.url);   // without SubtleCrypto nothing can be checked, so nothing is deleted
  return null;
}

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET' || !localRequest(request)) return;
  const url = new URL(request.url);
  const immutable = BUNDLE.test(url.pathname) || PART.test(url.pathname), data = url.pathname.endsWith('/manifest.json') || immutable;
  // The explicit app updater checks a fresh root document before navigation. Treat that fetch like
  // navigation too: never serve a cached online response as proof that the release is reachable.
  const shellDocument = url.pathname === ROOT.pathname || url.pathname === new URL('index.html', ROOT).pathname;
  const keep = typeof event.waitUntil === 'function' ? promise => event.waitUntil(promise) : null;
  if (request.mode === 'navigate' || shellDocument) event.respondWith(networkFirst(request, {fallback: new URL('./', ROOT), keep}));
  else if (data && immutable) event.respondWith(savedImmutable(request).catch(() => null).then(saved => saved || networkFirst(request, {data: true})));
  else if (data) event.respondWith(networkFirst(request, {data: true}));
  else event.respondWith(caches.match(request).then(cached => cached || fetch(request).then(response => rememberShell(request, response, keep))));
});
