// Hosting adapter. Injected before the existing startup; the desktop engine and UI stay intact.
if (APP_CONFIG.mode === 'static') {
  const site = {manifest: null, sequence: 0, controller: null, originalBundle: null, loadedEntry: null, lastCheck: 0};
  let pendingInstallPrompt = null;
  // Capture the pristine shell before the UI renders any visitor selections into it.
  const exportShell = document.documentElement.cloneNode(true);
  const originalChrome = chrome;
  const originalRender = render;
  const originalAlerts = alerts;
  const oldDataView = dataView;
  const allowed = ['bronze', 'silver', 'gold', 'platinum', 'diamond', 'master', 'paragon'];
  const baseURL = new URL('.', location.href);

  function installedApp() {
    return matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  }
  function syncInstallButton() {
    const button = $('#install-app');
    if (button) button.classList.toggle('hide', installedApp());
  }
  async function installSharedApp() {
    if (installedApp()) return toast('The app is already installed on this device.');
    if (pendingInstallPrompt) {
      const prompt = pendingInstallPrompt; pendingInstallPrompt = null;
      await prompt.prompt();
      const choice = await prompt.userChoice;
      syncInstallButton();
      return toast(choice.outcome === 'accepted' ? 'App installed. Open it from your apps or Start menu.' : 'Installation cancelled.');
    }
    const apple = /iphone|ipad|ipod/i.test(navigator.userAgent);
    detail('Install this app', apple
      ? '<p>In Safari, tap <strong>Share</strong>, then <strong>Add to Home Screen</strong>, then <strong>Add</strong>.</p><p>The app will open from its own icon and keep using the same daily cloud data.</p>'
      : '<p>Open your browser menu and choose <strong>Install Predecessor Meta</strong> or <strong>Apps</strong>, then <strong>Install this site as an app</strong>.</p><p>After installation it opens in its own window and keeps using the same daily cloud data.</p>');
  }
  window.addEventListener('beforeinstallprompt', event => { event.preventDefault(); pendingInstallPrompt = event; syncInstallButton(); });
  window.addEventListener('appinstalled', () => { pendingInstallPrompt = null; syncInstallButton(); toast('App installed.'); });
  const appUpdate = {latest: null, checked: 0, busy: false, applying: false, message: 'Check for interface updates separately from game data.'};
  const releaseVersion = value => typeof value === 'string' && /^\d{1,4}\.\d{1,4}\.\d{1,4}$/.test(value) ? value : null;
  const newerRelease = value => {
    if (!releaseVersion(value) || !releaseVersion(APP_CONFIG.tool_version)) return false;
    const current = APP_CONFIG.tool_version.split('.').map(Number), next = value.split('.').map(Number);
    for (let i = 0; i < 3; i++) if (next[i] !== current[i]) return next[i] > current[i];
    return false;
  };
  // The running version, said once: a message that already names it stands alone.
  function appStateText() { const v = 'v' + APP_CONFIG.tool_version, m = appUpdate.message || ''; return m.includes(v) ? m : 'Running ' + v + (m ? ' · ' + m : ''); }
  function appUpdateHTML() {
    // 2.37.0: one compact row. Updates keep the saved match, favourites and playstyles; game data updates separately (button title).
    return '<section class="panel app-update-row" aria-label="App updates"><p><span data-app-state>' + esc(appStateText()) + '</span></p><div class="actions"><button data-app-check title="Updates keep your saved match, favourites and playstyles. Game data updates separately.">Check app update</button><button class="primary hide" data-app-apply>Update app</button></div></section>';
  }
  const oldMore = moreView;
  moreView = function() { return oldMore() + appUpdateHTML(); };
  function renderAppUpdate() {
    let banner = $('#app-update-notice');
    if (!banner) {
      banner = document.createElement('section'); banner.id = 'app-update-notice';
      banner.className = 'panel app-update-notice hide'; banner.setAttribute('aria-label', 'App update available');
      banner.innerHTML = '<p data-app-state></p><button class="primary" data-app-apply>Update app</button>';
      $('#main').before(banner);
    }
    banner.classList.toggle('hide', !appUpdate.latest);
    document.querySelectorAll('[data-app-state]').forEach(node => {
      const text = appStateText(); if (node.textContent !== text) node.textContent = text;
    });
    document.querySelectorAll('[data-app-check]').forEach(button => {button.disabled = appUpdate.busy || appUpdate.applying; button.textContent = appUpdate.busy ? 'Checking app…' : 'Check app update';});
    document.querySelectorAll('[data-app-apply]').forEach(button => {button.classList.toggle('hide', !appUpdate.latest); button.disabled = appUpdate.applying; button.textContent = appUpdate.applying ? 'Opening update…' : 'Update app';});
  }
  function observeAppRelease(manifest, response) {
    if (response.headers.get('X-Predecessor-Cache') === 'offline') {
      appUpdate.message = 'Offline · running v' + APP_CONFIG.tool_version + '. App updates cannot be verified until connected.';
      renderAppUpdate(); return false;
    }
    const version = releaseVersion(manifest?.app?.version);
    if (!version) return false;
    appUpdate.checked = Date.now(); appUpdate.latest = newerRelease(version) ? version : null;
    appUpdate.message = appUpdate.latest ? 'App v' + version + ' is available. Update when ready; your saved match, favourites and playstyles stay.' : version === APP_CONFIG.tool_version ? 'You are running the latest app · v' + APP_CONFIG.tool_version + '.' : 'Running v' + APP_CONFIG.tool_version + ' · the site currently publishes v' + version + '.';
    renderAppUpdate(); return true;
  }
  const workerRegistration = 'serviceWorker' in navigator
    ? navigator.serviceWorker.register(new URL('sw.js', baseURL), {scope: './', updateViaCache: 'none'}).catch(() => null)
    : Promise.resolve(null);
  async function checkAppRelease(force = false) {
    if (appUpdate.busy || appUpdate.applying || (!force && Date.now() - appUpdate.checked < 300000)) return;
    appUpdate.busy = true; appUpdate.checked = Date.now(); renderAppUpdate();
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await getJSON(siteURL(APP_CONFIG.manifest), controller.signal), manifest = await response.json();
      validateManifest(manifest);
      if (!observeAppRelease(manifest, response)) throw Error('A fresh app version could not be verified.');
      workerRegistration.then(registration => registration?.update()).catch(() => {});
    } catch {
      appUpdate.message = 'App update check unavailable. Keep using this version and try again when connected.';
    } finally { clearTimeout(timeout); appUpdate.busy = false; renderAppUpdate(); }
  }
  async function applyAppRelease() {
    if (appUpdate.applying || !appUpdate.latest) return;
    appUpdate.applying = true; renderAppUpdate();
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 15000);
    try {
      // Check a fresh document before leaving the usable one. Never clear caches or saved data.
      const target = new URL(location.href); target.searchParams.set('release', appUpdate.latest); target.searchParams.set('app_update', appUpdate.latest);
      const response = await fetch(target, {cache: 'no-store', credentials: 'same-origin', signal: controller.signal});
      if (!response.ok || response.headers.get('X-Predecessor-Cache') === 'offline') throw Error('Update unavailable');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const version = doc.querySelector('meta[name="predecessor-app-version"]')?.content;
      if (version !== appUpdate.latest || !newerRelease(version)) throw Error('The new interface is not available yet');
      save(); saveCompanionPrefs();
      const savedPlan = JSON.parse(localStorage.getItem('predecessor-planner-v2') || 'null');
      const savedMatch = JSON.parse(sessionStorage.getItem(matchKey) || 'null');
      const savedPrefs = JSON.parse(localStorage.getItem(prefsKey) || 'null');
      if (!savedPlan || ['locks','enemies','bans','me','bracket'].some(k => JSON.stringify(savedPlan[k]) !== JSON.stringify(S[k])) || JSON.stringify(savedMatch?.contexts) !== JSON.stringify(S.liveContexts) || JSON.stringify(savedPrefs) !== JSON.stringify(companionPrefs)) throw Error('Save unavailable');
      target.hash = navigationHash(navigationState());
      location.replace(target.href);
    } catch {
      appUpdate.message = 'The update could not be opened safely. This screen and your picks are unchanged. Try again when connected.';
    } finally { clearTimeout(timeout); appUpdate.applying = false; renderAppUpdate(); }
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-app-check],[data-app-apply]'); if (!button) return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (button.hasAttribute('data-app-apply')) applyAppRelease(); else checkAppRelease(true);
  }, true);
  const resumeAppCheck = () => { if (document.visibilityState === 'visible') checkAppRelease(); };
  window.addEventListener('pageshow', event => { if (event.persisted) resumeAppCheck(); });
  window.addEventListener('focus', resumeAppCheck);
  window.addEventListener('online', () => checkAppRelease(true));
  document.addEventListener('visibilitychange', resumeAppCheck);

  function siteURL(path) {
    if (!/^(manifest\.json|bundles\/[a-z]+-(?:(?:core|guide|catalog|history|shared|hero-[a-z0-9-]+)-)?[a-f0-9]{64}\.json)$/.test(path || '')) throw Error('Invalid publication path');
    return new URL(path, baseURL).href;
  }
  function cohort() { return site.manifest?.cohorts?.[S.bracket]; }
  // The official description review is confirmed on the website only by the latest verified cloud check of this same
  // publication content (its signature: a hotfix edits the article without changing the version), made within 30 hours,
  // while online and after a successful check. Otherwise the shared rule applies: pending, or a named failure.
  const baseDefinitionReviewStatus = definitionReviewStatus;
  definitionReviewStatus = function () {
    const review = B?.definition_review, check = site.manifest?.patch_check, entry = site.loadedEntry;
    let recent = false; try { recent = !!check?.checked_at && E.sourceCurrency({status: 'ok', fetched_at: check.checked_at}).state === 'current'; } catch { recent = false; }
    const confirmed = review?.status === 'reviewed for current patch' && check?.status === 'verified'
      && typeof check.signature === 'string' && check.signature === entry?.source_signature
      && check.version === review.patch && B.official?.status === 'verified' && B.official?.live?.version === review.patch && recent
      && B.recommendation_context?.status !== 'withheld' && B.guidance?.status === 'reviewed for current patch'
      && !entry.saved_copy && !site.checkFailed && !connectionLost && navigator.onLine;
    return confirmed ? review.status : baseDefinitionReviewStatus();
  };
  const statusDetail = detail;
  detail = function (title, body, refresh) { site.dialogStatus = B ? definitionReviewStatus() : ''; return statusDetail(title, body, refresh); };
  // The bytes of a publication are either its compact core or, as a fallback, its full bundle.
  const publicationBytes = (entry, url) => !!url && (url === entry?.url || url === entry?.projection?.core?.url);
  function latestVerifiedPatch() { return site.manifest?.patch_check?.status === 'verified' ? site.manifest.patch_check : site.manifest?.last_verified_patch_check; }
  function publicationChanged(entry) {
    const check = latestVerifiedPatch();
    return check?.status === 'verified' && entry?.source_signature && check.signature !== entry.source_signature;
  }
  // 2.44.0: the official patch notes are checked every hour; the wording follows the published schedule.
  const GRADES = {keepCollectedGrades: true};   // the page says when it isn't being updated, so its reviewed grades stay
  // 28 Dec 2026 (owner's decision): the publisher runs every hour, so when neither a publication nor a patch check has
  // happened for over 30 hours the site has stopped updating, and it says that instead of naming a next attempt. Only a
  // manifest that this browser just read can show it: a saved copy or a failed check says nothing about the site.
  function notUpdating() {
    const m = site.manifest, last = Math.max(Date.parse(m?.published_at) || 0, Date.parse(m?.patch_check?.checked_at) || 0);
    return !!B && last > 0 && Date.now() - last > 30 * 3600000 && !connectionLost && navigator.onLine && !site.checkFailed && !site.loadedEntry?.saved_copy;
  }
  function collectedOn() { return date(B.generated_at) + (B.official?.live?.version ? ', on patch v' + B.official.live.version : ''); }
  function patchEvery() { const h = Number(site.manifest?.schedule?.patch_check_hours) || 1; return h === 1 ? 'hour' : h + ' hours'; }
  function nextDaily() {
    const [hour, minute] = (site.manifest?.schedule?.daily_utc || '17:23').split(':').map(Number);
    const next = new Date(); next.setUTCHours(hour, minute, 0, 0);
    if (next <= new Date()) next.setUTCDate(next.getUTCDate() + 1);
    return next.toLocaleString();
  }
  // 2.46.0 (freshness Phase 5): why this rank's data is old and when the next attempt is, from the published manifest.
  // A cause is named only when the manifest records one; otherwise the label says when the last collection finished.
  siteStoppedLine = () => notUpdating() ? 'Not being updated · data from ' + dayDate(B.generated_at) : '';
  staleWhyNext = function () {
    const m = site.manifest; if (!m) return null;
    if (notUpdating()) return {why: 'The data shown is from ' + collectedOn() + '.', next: 'Later game changes aren’t covered.', check: 'New patch notes aren’t being checked.'};
    const entry = site.loadedEntry || cohort(), attempt = entry?.last_attempt || {}, retry = m.required_retry || {}, collector = m.local_collector || {};
    const at = value => { const t = Date.parse(value); return Number.isFinite(t) ? new Date(t).toLocaleString() : 'an unknown time'; };
    const why = m.collection_paused_reason ? 'Collection is paused: ' + m.collection_paused_reason
      : attempt.status && attempt.status !== 'ok' ? 'The last collection attempt for this rank ' + (attempt.status === 'failed' ? 'failed' : 'was ' + attempt.status) + ' (' + at(attempt.at) + ')' + (attempt.errors?.length ? ': ' + attempt.errors[0] : '')
      : retry.blocked ? 'A required source blocked the last collection'
      : collector.checked_at && Date.now() - Date.parse(collector.checked_at) > 6 * 3600000 ? 'The Windows collector has not checked in since ' + at(collector.checked_at) + '; only it can read Pred.gg'
      : 'No collection has finished since ' + at(entry?.generated_at || m.last_full_attempt_at);
    const nextAt = retry.pending && retry.next_at ? retry.next_at : m.next_expected_attempt_at, due = Date.parse(nextAt);
    const next = !Number.isFinite(due) ? 'Next attempt: not scheduled; the hourly check continues.'
      : due < Date.now() ? 'Next attempt was due ' + at(nextAt) + ' and has not finished yet.' : 'Next attempt: ' + at(nextAt) + ' (your time).';
    return {why: String(why).replace(/\.?$/, '.'), next, check: 'The official patch notes are checked every ' + patchEvery() + '.'};
  };
  // Material (always visible) and detail (Status details) notices of the website; see materialAlerts/alerts in ui.js.
  function publishedMaterial() {
    const entry = site.loadedEntry || cohort(), check = latestVerifiedPatch();
    let result = '';
    if (notUpdating()) return note('<strong>This site isn’t being updated right now.</strong> The data shown is from ' + esc(collectedOn()) + '. Later game changes aren’t covered.', true);
    if (site.manifest?.collection_paused_reason) result += note(esc(site.manifest.collection_paused_reason), true);
    if (site.manifest?.collection_host !== 'cloud' && site.manifest?.local_collector?.checked_at && Date.now()-Date.parse(site.manifest.local_collector.checked_at)>30*3600000) result += note('The Windows updater has not checked in for over 30 hours. Showing the last successful data. Updates resume when the PC is on, signed in and connected.', true);
    if (B && Date.now() - Date.parse(B.generated_at) > 30 * 3600000) { const x = staleWhyNext(); result += note('This bundle is more than 30 hours old. ' + esc(x ? x.why + ' ' + x.next : 'The scheduled update may have failed or been delayed.') + ' Its source dates have not changed.', true); }
    if (publicationChanged(entry)) result += note('Official patch content changed after this bundle was collected. Showing the previous dated statistics; written guidance needs review. ' + link(check.url, 'Latest official notes'), true);
    return result;
  }
  function publishedDetails() {
    const check = latestVerifiedPatch();
    let result = '';
    if (site.manifest?.source_pauses?.pred && !predAvailability()) result += note('Pred.gg update unavailable: ' + esc(site.manifest.source_pauses.pred), true);
    if (check?.announcements?.length) result += note('Upcoming: ' + check.announcements.map(a => link(a.url, 'v' + a.version) + ' · ' + esc(a.release_date || 'release date unconfirmed')).join('; ') + '. Announcements are separate from live data.');
    return result;
  }
  alerts = function() { return publishedDetails() + originalAlerts(); };
  const originalMaterial = materialAlerts;
  materialAlerts = function() { return publishedMaterial() + originalMaterial(); };
  dataView = function() {
    return (companionMedia.matches && notUpdating() ? note(esc(siteStoppedLine()), true) : '') + oldDataView() + appUpdateHTML() + '<details id="source-update-method" class="reference-fold" data-keep="source-update-method"><summary>How updates work & optional sources</summary><div class="detail-content">' + note((notUpdating() ? '' : (site.manifest?.collection_paused_reason ? 'Statistical updates are paused; the reason is displayed above. ' : 'Shared website: available sources update daily in the cloud, independently of your PC, with an extra collection after a live patch change. ') + 'Official patch checks run every ' + patchEvery() + '. ') + 'Check updates loads the latest publication. It does not start a scrape. Calculated rankings and suggestions use that evidence; authored recommendations need a separate reviewed update. Your picks stay in this browser.') + (site.manifest?.optional_sources?.pred ? note(esc(site.manifest.optional_sources.pred.note)) : '') + '</div></details>';
  };
  chrome = function() {
    originalChrome();
    renderAppUpdate();
    $('#connection').textContent = 'SHARED WEBSITE · YOUR MATCH STAYS IN THIS BROWSER';
    $('#refresh').textContent = latestStatus.busy ? 'Checking…' : 'Reload latest data';
    $('#refresh').disabled = !!latestStatus.busy;
    $('#bracket').disabled = false;
    $('#export').disabled = !B;
    $('#quit').classList.add('hide');
    const verified = latestVerifiedPatch();
    if (verified?.version) $('#patch-strip .patch-cell').innerHTML = `<div><small>${site.manifest?.patch_check?.status === 'verified' ? 'Game patch' : 'Last verified patch'}</small><strong>v${esc(verified.version)}</strong></div>${link(verified.url,'Official notes')}`;
    stableHTML('#bracket', options(allowed.map(b => [b, (site.manifest?.cohorts?.[b]?.label || b[0].toUpperCase()+b.slice(1)+'+') + (site.manifest && site.manifest.cohorts[b]?.status !== 'available' ? ' · unavailable' : '')]), S.bracket));
    $('#freshness').textContent += notUpdating() ? '' : site.manifest?.collection_host === 'cloud' ? ' Daily cloud update target: ' + nextDaily() + ' (your time). Your PC can be off. Patch checks every ' + patchEvery() + '; schedules can be delayed.' : site.manifest?.local_collector?.checked_at ? ' Windows updater: '+date(site.manifest.local_collector.checked_at)+'. Checks every three hours while your PC is on and signed in; full data daily or after a live patch change.' : site.manifest?.collection_paused_reason ? ' Statistical updates paused. Official patch checks every ' + patchEvery() + '.' : ' Daily update target: ' + nextDaily() + ' (your time). Patch checks every ' + patchEvery() + '; schedules can be delayed.';
    if (site.manifest?.patch_check?.checked_at) $('#freshness').textContent += ' Official check: ' + date(site.manifest.patch_check.checked_at) + '.';
    if (latestStatus.checkedAt) $('#freshness').textContent += ' Browser last checked: ' + date(latestStatus.checkedAt) + '.';
    if (B) $('#freshness').textContent += ' Core Statz health is separate from optional Pred.gg availability. Your match and favourites are saved in this browser.';
    setText('#progress', latestStatus.message || 'Loading the latest published data…');   // 2.52.0: only when it changes (a live region)
    $('#progress').classList.toggle('failed',!!latestStatus.errors?.some(e=>isMaterialError(e)));
    if (!B && !latestStatus.busy) $('#main').innerHTML = empty(latestStatus.message || 'No successful publication is available for this bracket yet. Choose another bracket.');
  };
  render = function() {
    originalRender();
    renderAppUpdate();
    if ($('#detail')?.open && detailRefresh && B && definitionReviewStatus() !== site.dialogStatus) {
      if (site.dialogStatus && $('#detail-body').textContent.includes(site.dialogStatus)) rebuildDialog(); else site.dialogStatus = definitionReviewStatus();
    }
    if (!B && !latestStatus.busy) $('#main').innerHTML = empty(latestStatus.message || 'Loading the latest published data…');
  };

  async function getJSON(url, signal) {
    // Protected previews require their same-origin login cookie; never send it cross-origin.
    const response = await fetch(url, {signal, cache: 'no-store', credentials: 'same-origin'});
    if (!response.ok) throw Error('Website data request returned HTTP ' + response.status);
    return response;
  }
  function validateManifest(manifest) {
    if (![1,2].includes(manifest?.schema) || !manifest.cohorts || !Number.isFinite(Date.parse(manifest.published_at))) throw Error('Published status has an invalid format');
    for (const [key, entry] of Object.entries(manifest.cohorts)) {
      if (!allowed.includes(key) || !['available', 'unavailable'].includes(entry.status)) throw Error('Invalid published rank bracket');
      if (entry.status === 'available') {
        if (!/^[a-f0-9]{64}$/.test(entry.sha256 || '') || entry.url !== 'bundles/' + key + '-' + entry.sha256 + '.json') throw Error('Invalid bundle identity');
        siteURL(entry.url);
        if (entry.projection) {
          const p = entry.projection, part = (kind, value) => { if (!/^[a-f0-9]{64}$/.test(value?.sha256 || '') || value.url !== 'bundles/' + key + '-' + kind + '-' + value.sha256 + '.json') throw Error('Invalid evidence identity'); siteURL(value.url); };
          try {
            if (![1, 2, 3].includes(p.version) || !p.heroes || typeof p.heroes !== 'object') throw Error('Unsupported publication format');
            part('core', p.core); if (p.version >= 2) part('guide', p.guide); if (p.version >= 3) { part('catalog', p.catalog); part('history', p.history); } part('shared', p.shared);
            for (const [slug, value] of Object.entries(p.heroes)) { if (!/^[a-z0-9-]+$/.test(slug)) throw Error('Invalid evidence identity'); part('hero-' + slug, value); }
          } catch (error) { console.warn('The ' + key + ' evidence files are not used (' + error.message + '); the full bundle is loaded instead.'); delete entry.projection; }
        }
      }
    }
  }
  async function fetchBundle(entry, bracket, signal, primary = true) {
    let bytes, url = entry.url, data;
    if (entry.projection?.core) {
      try { ({bytes, value: data} = await verifiedJSON(entry.projection.core, signal, 'Published bundle checksum did not match; keeping the previous data')); url = entry.projection.core.url; }
      catch (error) { if (signal?.aborted || /checksum/.test(error.message)) throw error; bytes = null; }   // e.g. offline with only the full copy saved
    }
    if (!bytes) {
      const response = await getJSON(siteURL(entry.url), signal);
      bytes = await response.arrayBuffer();
      if (!globalThis.crypto?.subtle) throw Error('This shared site requires HTTPS to verify its data');
      const hash = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), b => b.toString(16).padStart(2, '0')).join('');
      if (hash !== entry.sha256) throw Error('Published bundle checksum did not match; keeping the previous data');
      data = JSON.parse(new TextDecoder().decode(bytes)); url = entry.url;
    }
    if (data?.schema !== 3 || data.bracket?.segment !== bracket || !data.heroes || !Object.keys(data.heroes).length || !Array.isArray(data.tier_list) || data.generated_at !== entry.generated_at) throw Error('Published bundle does not match the selected bracket or date');
    if (primary) site.verifiedBytes = {url, bytes};   // offline copy only after the checks above passed
    return data;
  }
  // Offline copies are written here, by the page, and only for a bundle that passed its checksum and structure
  // checks. Order matters: save the new bundle, then a manifest that describes exactly what is saved, and only
  // then remove this bracket's older bundle. A failure at any step leaves the previous saved copy usable.
  // Named with the 'predecessor-meta-' prefix on purpose: if the website is ever rolled back to 2.24 or earlier, that
  // release's worker deletes this cache (and this release's shell) instead of serving a frozen copy from it.
  const DATA_CACHE = 'predecessor-meta-data-v1';
  const savedBracket = url => (new URL(url).pathname.match(/\/bundles\/([a-z]+)-(?:core-)?[a-f0-9]{64}\.json$/) || [])[1];
  const evidenceBracket = url => (new URL(url).pathname.match(/\/bundles\/([a-z]+)-(?:shared|guide|catalog|history|hero-[a-z0-9-]+)-[a-f0-9]{64}\.json$/) || [])[1];
  const savedURL = value => siteURL(value?.projection?.core?.url || value.url);
  const fullBracket = url => (new URL(url).pathname.match(/\/bundles\/([a-z]+)-[a-f0-9]{64}\.json$/) || [])[1];
  // {saved, worker} when the offline store can be read, null when it cannot (then nothing is claimed either way).
  async function savedOnThisDevice(bracket) {
    try {
      if (!globalThis.caches) return null;
      const saved = (await (await caches.open(DATA_CACHE)).keys()).some(r => savedBracket(r.url) === bracket);
      const worker = !!(await navigator.serviceWorker?.getRegistration?.().catch(() => null));
      return {saved, worker};
    } catch { return null; }
  }
  // True when `incoming` was published before the saved copy's publication (both dated); equal or undated is not older.
  const olderPublication = (incoming, saved) => { const a = Date.parse(incoming?.published_at), b = Date.parse(saved?.published_at); return Number.isFinite(a) && Number.isFinite(b) && a < b; };
  // Whether the site serves exactly this publication now (asked fresh, past every cache): the time it was seen serving
  // it (the server's Date, else this device's clock), or 0 when it does not or cannot be read. A rollback withdraws
  // only publications dated before that time (Codex verify of PR #241, VERIFY-4 h): a release published after the
  // check was never withdrawn by the site, even if a paused tab only acts on its check later.
  async function liveServes(manifestURL, manifest) {
    try {
      const response = await fetch(manifestURL + (manifestURL.includes('?') ? '&' : '?') + 'commit=' + Date.now(), {cache: 'no-store', credentials: 'same-origin'});
      if (!response.ok || response.headers.get('X-Predecessor-Cache') === 'offline') return 0;
      if ((await response.json())?.published_at !== manifest.published_at) return 0;
      const served = Date.parse(response.headers.get('Date') || '');
      return Number.isFinite(served) ? served : Date.now();
    } catch { return 0; }
  }
  // When the site was seen serving a loaded manifest: the server's Date, else this device's clock; an offline copy has none.
  const servedTimes = new WeakMap();
  function noteServed(manifest, response) {
    if (response.headers.get('X-Predecessor-Cache') === 'offline') return;
    const at = Date.parse(response.headers.get('Date') || '');
    servedTimes.set(manifest, Number.isFinite(at) ? at : Date.now());
  }
  // Without Web Locks, this tab's own commits still run one at a time (other tabs are handled inside commitNow).
  let commitChain = Promise.resolve();
  function serialCommit(run) { const next = commitChain.then(run, run); commitChain = next.catch(() => {}); return next; }
  async function commitPublication(manifest, bracket, entry, loaded) {
    if (!globalThis.caches || connectionLost) return;
    // One commit at a time across every open tab, so no tab writes a manifest from an outdated view of what is saved.
    const commit = () => commitNow(manifest, bracket, entry, loaded);
    try {
      const saved = await (navigator.locks?.request ? navigator.locks.request('predecessor-offline-commit', () => commitNow(manifest, bracket, entry, loaded, true)) : serialCommit(commit));
      if (saved === 'superseded') return;   // a newer check of this rank saves it
      if (saved) { site.offlineProblem = null; if (loaded && site.loadedBytes === loaded) site.loadedBytes = null; }
      else site.offlineProblem = 'This rank is not saved for offline use yet. Reload latest data while online to save it.';
    } catch (error) {
      site.offlineProblem = error?.name === 'QuotaExceededError' ? 'This device is out of storage for offline copies. The app still works online; free some space to keep ranks available offline.'
        : 'The offline copy could not be saved. The app still works online.';
    }
  }
  // Each saved bundle and evidence file names the publication it was saved for, so a tab only removes files that
  // belong to its own or an older publication, never a newer one another tab saved at the same moment.
  const PUBLISHED_HEADER = 'X-Predecessor-Published';
  const stamped = manifest => ({'Content-Type': 'application/json', [PUBLISHED_HEADER]: String(manifest?.published_at || '')});
  async function savedForNewer(data, url, manifest) {
    try { return olderPublication(manifest, {published_at: (await data.match(url))?.headers.get(PUBLISHED_HEADER)}); } catch { return true; }
  }
  // Every commit also saves its manifest under its own name (saved-manifests/<published_at>.json), never overwritten
  // by another publication, and whoever reads the saved manifest takes the newest of the main copy and these. So two tabs
  // writing at the same moment without Web Locks can only ever leave the newer publication standing, whatever order
  // their writes land in (Muse review of PR #241): the older tab's main write is repaired by the next read, and the
  // worker does the same before it serves the manifest offline (sw.js adoptNewestCopy). A verified rollback removes
  // the copies of the publications it withdrew, and its own copy outranks them while any are left (standsOver).
  const MANIFEST_COPIES = 'saved-manifests/';
  // A cache-only address, never fetched from the site, so it is built here rather than by siteURL (which accepts
  // only published paths). The name holds letters, digits and dashes only.
  // A rollback's copy carries its mark in its name, so a later unmarked save of the same publication is written
  // beside it, never over it (Codex verify of PR #241, VERIFY-4 h: a delayed unmarked write hid the mark).
  const copyName = value => String(value || 'undated').replace(/[^0-9A-Za-z]/g, '-');
  const copyURL = manifest => new URL(MANIFEST_COPIES + copyName(manifest?.published_at)
    + (manifest?.saved_rollback?.withdrawn ? '--withdrew-' + copyName(manifest.saved_rollback.withdrawn) : '')
    + (manifest?.saved_seen ? '--seen-' + copyName(manifest.saved_seen) : '') + '.json', baseURL).href;
  const isCopy = url => new URL(url).pathname.includes('/' + MANIFEST_COPIES);
  // Which saved manifest stands: the later publication, except that a saved rollback stands over every publication
  // it withdrew (saved_rollback.withdrawn and anything between), so a rollback whose copy is written stands even
  // while its tab has not yet written main (Muse review of PR #241). Of two saves of the same publication, the one
  // that withdrew more stands, so an unmarked save never hides a rollback's mark. Each save also records when the
  // site was last seen serving it (saved_seen, part of its copy's name, so a copy's order never changes under its
  // name). Where both saves have one, the later stands: a rollback tab paused after its live check cannot outrank what
  // the site was seen serving after that check (Codex verify of PR #241, VERIFY-7 h). sw.js adoptNewestCopy uses the
  // same order.
  const withdrew = (a, b) => { const w = Date.parse(a?.saved_rollback?.withdrawn), p = Date.parse(b?.published_at); return Number.isFinite(w) && Number.isFinite(p) && olderPublication(a, b) && p <= w; };
  const mark = value => { const w = Date.parse(value?.saved_rollback?.withdrawn); return Number.isFinite(w) ? w : -Infinity; };
  const seen = value => { const at = Date.parse(value?.saved_seen); return Number.isFinite(at) ? at : NaN; };
  const standsOver = (a, b) => !!a && (!b || (a.published_at === b.published_at ? mark(a) > mark(b) || (mark(a) === mark(b) && seen(a) > seen(b))
    : seen(a) > seen(b) || (!(seen(a) < seen(b)) && (withdrew(a, b) || (!withdrew(b, a) && olderPublication(b, a))))));
  // `locked` is true when Web Locks serialize every tab's commit. Without them, the Cache API has no compare-and-
  // delete, so a commit never removes a saved bundle or evidence file, not even its own (a paused stale tab removed a
  // rollback's copy and bundle that were written after it looked: Codex verify of PR #241, VERIFY-4 h; a newer tab
  // can list the same checksum-named file: Muse review at 307c8db). It removes only manifest copies: its own when it
  // does not stand, those of the same publication it outranks, and on a verified rollback those of the publications it
  // withdrew, each only while its own copy outranks them. Which saved manifest stands is
  // decided by standsOver whatever is left.
  async function commitNow(manifest, bracket, entry, loaded, locked = false) {
    const overtaken = () => S.bracket === bracket && !!site.loadedEntry && site.loadedEntry !== entry
      && (site.loadedEntry.sha256 !== entry.sha256 || site.loadedEntry.projection?.core?.sha256 !== entry.projection?.core?.sha256);
    if (overtaken()) return 'superseded';
    const data = await caches.open(DATA_CACHE), manifestURL = siteURL(APP_CONFIG.manifest);
    if (overtaken()) return 'superseded';
    // A saved manifest without a readable date or with damaged ranks says nothing about which publication it is, so it
    // counts as absent: it neither stands over a dated one nor hides it (Codex verify of PR #241 at 0376232; sw.js placed).
    const placed = value => value && Number.isFinite(Date.parse(value.published_at)) && value.cohorts && typeof value.cohorts === 'object' && !Array.isArray(value.cohorts)
      && Object.values(value.cohorts).every(entry => entry && typeof entry === 'object') ? value : null;
    if (!placed(manifest)) return false;   // never saved over a publication that can be placed in time
    const readJSON = async url => { try { return placed(await (await data.match(url))?.json()); } catch { return null; } };
    const copies = async () => (await data.keys()).map(key => key.url).filter(isCopy);
    // The newest saved publication: the main copy, or a newer one another tab saved under its own name.
    const savedManifest = async () => {
      let newest = await readJSON(manifestURL);
      for (const url of await copies()) { const copy = await readJSON(url); if (standsOver(copy, newest)) newest = copy; }
      return newest;
    };
    // A tab still running an earlier release writes only the main copy: saving late, it leaves its own older manifest there
    // and removes the newer bundle of its rank (Codex verify of PR #241 at a52a9b1). That manifest is not the one that
    // stands, but it describes the bundle that is left, so it may supply a fallback. Read before this commit writes.
    const main = await readJSON(manifestURL);
    const previous = await savedManifest();
    // The bytes are stored at the address they were loaded from (the core, or the full bundle); the address
    // contains the checksum, so a copy already saved there holds these exact bytes.
    const target = loaded?.bytes && publicationBytes(entry, loaded.url) ? siteURL(loaded.url) : null;
    // Which bundle each rank of a manifest opens offline. A rank whose published bundle is saved uses that entry;
    // otherwise the newest saved bundle a kept manifest describes, with its own dates, and the published entry beside
    // it (published_entry). So a later look at what is saved can always return to the published bundle: another tab may
    // save it after this one looked (Codex verify of PR #241, VERIFY-8).
    const publishedEntry = value => value?.published_entry || value;
    const describe = async (base, others) => {
      const saved = new Set((await data.keys()).map(key => key.url));
      const has = value => value?.status === 'available' && /^[a-f0-9]{64}$/.test(value.sha256 || '') && typeof value.url === 'string' && (saved.has(savedURL(value)) || saved.has(siteURL(value.url)));
      const cohorts = {};
      for (const [key, listed] of Object.entries(base.cohorts || {})) {
        const value = publishedEntry(listed);
        if (value.status !== 'available' || has(value)) { cohorts[key] = value; continue; }
        const fallback = [listed, ...others.flatMap(other => [other?.cohorts?.[key], publishedEntry(other?.cohorts?.[key])])].filter(has)
          .reduce((best, entry) => !best || Date.parse(entry.generated_at) > Date.parse(best.generated_at) ? entry : best, null);
        if (fallback) { const {published_entry, ...entry} = fallback; cohorts[key] = {...entry, saved_copy: true, published_entry: value}; continue; }
        cohorts[key] = value;
        const other = [...saved].find(url => fullBracket(url) === key);
        if (!other) continue;   // nothing is saved for this bracket; it stays as published
        try {
          // Saved by an earlier release and not described yet: describe it from the bundle itself. Its patch
          // signature is unknown, so it is treated as possibly out of date, never as current.
          const bundle = await (await data.match(other)).json(), digest = other.match(/-([a-f0-9]{64})\.json$/)[1];
          cohorts[key] = {label: value.label, status: 'available', sha256: digest, url: 'bundles/' + key + '-' + digest + '.json', generated_at: bundle.generated_at, source_signature: 'unverified-saved-copy', saved_copy: true,
            source_dates: Object.fromEntries(Object.entries(bundle.sources || {}).map(([k, v]) => [k, {status: v?.status, fetched_at: v?.fetched_at, ...(v?.discontinued_after_patch ? {discontinued_after_patch: v.discontinued_after_patch} : {})}])), published_entry: value};
        } catch { cohorts[key] = value; }
      }
      return cohorts;
    };
    // Leaves the standing publication in the main copy, describing what is saved now, and returns it. Every write is
    // followed by another look, so whichever tab writes last also sees every bundle saved before its write. A copy of
    // a publication that an earlier one withdrew never supplies a fallback.
    const settle = async (own = null, others = []) => {
      let final = null;
      for (let tries = 0; tries < 10; tries++) {
        const kept = [main, ...await Promise.all([manifestURL, ...await copies()].map(readJSON))].filter(Boolean);
        final = await savedManifest();
        if (!final) return null;
        const usable = kept.filter(copy => copy.published_at === final.published_at
          || (olderPublication(copy, final) && !kept.some(earlier => olderPublication(earlier, copy) && standsOver(earlier, copy))));
        const body = JSON.stringify({...final, cohorts: await describe(final, [...others, ...usable])});
        const stale = [];
        if (JSON.stringify(await readJSON(manifestURL)) !== body) stale.push(manifestURL);
        // This tab's own copy says the same as main; one that a later save of the same publication outranks is removed.
        const copy = own && final.published_at === manifest.published_at ? await readJSON(own) : null;
        if (copy && copyURL(final) === own) { if (JSON.stringify(copy) !== body) stale.push(own); }
        else if (copy && standsOver(final, copy) && await data.match(copyURL(final))) await data.delete(own);
        if (!stale.length) break;
        for (const url of stale) await data.put(url, new Response(body, {headers: {'Content-Type': 'application/json'}}));
      }
      return final;
    };
    // When a newer saved publication stands, its manifest is left as it is. If it describes exactly the bundle this
    // tab verified (a rank unchanged between the two publications), those bytes are still saved, so the rank opens
    // offline; otherwise this tab's bytes are not this rank's newest and nothing is saved.
    const describedBy = newer => new Set([publishedEntry(newer?.cohorts?.[bracket])].filter(Boolean).flatMap(v => [v.url && siteURL(v.url), v.projection?.core?.url && siteURL(v.projection.core.url)]).filter(Boolean));
    const keepUnderNewer = async newer => {
      if (!target || !describedBy(newer).has(target)) return 'superseded';
      if (!(await data.match(target))) await data.put(target, new Response(loaded.bytes, {headers: stamped(newer)}));
      await settle();
      return true;
    };
    // PRED-M11 (audit #239 F16): another tab may have saved a newer publication while this one waited for the lock.
    // An older one never overwrites it, unless the site itself now serves this older publication (a verified rollback).
    // A saved rollback names the newest publication it withdrew (saved_rollback.withdrawn), so a tab still holding
    // that withdrawn publication, or one between, must also find it served before it replaces the rollback (Muse
    // review of PR #241). A publication newer than everything withdrawn is a new release and saves as usual.
    const withdrawnBy = saved => saved?.saved_rollback?.withdrawn;
    const mustBeServed = saved => olderPublication(manifest, saved) || (saved?.published_at !== manifest.published_at && !!seenAt && seen(saved) > seenAt) || (!!withdrawnBy(saved) && saved.published_at !== manifest.published_at
      && !olderPublication({published_at: withdrawnBy(saved)}, manifest));
    // seenAt: when the site was last seen serving this publication, 0 when unknown. A check made after reading a saved
    // publication is later than that one's own time, whatever the clocks say (the server's Date has whole seconds).
    let rollback = false, servedAt = 0, seenAt = servedTimes.get(manifest) || 0;
    const served = async after => {
      const at = await liveServes(manifestURL, manifest);
      if (at) { servedAt = Math.max(servedAt, at); seenAt = Math.max(seenAt, at, (seen(after) || 0) + 1); }
      return at;
    };
    if (mustBeServed(previous)) {
      if (!(await served(previous))) return keepUnderNewer(previous);
      rollback = true;
    }
    let wroteTarget = false;
    if (target && !(await data.match(target))) { await data.put(target, new Response(loaded.bytes, {headers: stamped(manifest)})); wroteTarget = true; }
    const saved = new Set((await data.keys()).map(key => key.url));
    const bundleURL = [target, entry.projection?.core?.url && siteURL(entry.projection.core.url), siteURL(entry.url)].find(url => url && saved.has(url));
    if (!bundleURL) return false;   // nothing verified is saved for this bracket, so there is nothing to describe
    if (overtaken()) return 'superseded';
    // Read the newest saved publication again just before writing: another tab may have saved since.
    const latest = await savedManifest();
    if (mustBeServed(latest)) {
      if (!(await served(latest))) {
        if (locked && wroteTarget && !describedBy(latest).has(target)) await data.delete(target);
        return keepUnderNewer(latest);
      }
      rollback = true;
    }
    // What this commit withdraws: on a rollback, the newest saved publication it replaces (and any withdrawn before);
    // a re-save of the same rollback keeps the mark; any other commit drops it.
    let withdrawn = null;
    const later = value => { if (value && (!withdrawn || Date.parse(value) > Date.parse(withdrawn)) && olderPublication(manifest, {published_at: value})
      && (!rollback || Date.parse(value) <= servedAt)) withdrawn = value; };
    if (rollback) { later(latest?.published_at); later(withdrawnBy(latest)); for (const url of await copies()) later((await readJSON(url))?.published_at); }
    else if (latest?.published_at === manifest.published_at) later(withdrawnBy(latest));
    const cohorts = await describe(manifest, [previous, latest]);
    if (latest?.published_at === manifest.published_at) seenAt = Math.max(seenAt, seen(latest) || 0);
    const own = {...manifest, cohorts, ...(withdrawn ? {saved_rollback: {withdrawn}} : {}), ...(seenAt ? {saved_seen: new Date(seenAt).toISOString()} : {})};
    const body = JSON.stringify(own), ownCopy = copyURL(own);
    // Within what this commit's live check withdrew: newer than this publication, and no later than the newest it withdrew.
    const withdrawnHere = value => !!withdrawn && olderPublication(manifest, {published_at: value}) && Date.parse(value) <= Date.parse(withdrawn);
    const write = async () => {
      if (target && !(await data.match(target))) { await data.put(target, new Response(loaded.bytes, {headers: stamped(manifest)})); wroteTarget = true; }
      // A served publication removes the copies it replaces: the ones it withdrew (a rollback), or a rollback that had
      // withdrawn this publication and is itself withdrawn now (a re-release). A copy the site was seen serving after
      // this commit's live check outranks it and stays (VERIFY-7 h: a paused rollback removed a later rollback's copy).
      for (const url of await copies()) {
        const copy = url === ownCopy ? null : await readJSON(url);
        if (copy && standsOver(own, copy) && (copy.published_at === own.published_at || (rollback && (withdrawnHere(copy.published_at) || withdrew(copy, manifest))))) await data.delete(url);
      }
      await data.put(ownCopy, new Response(body, {headers: {'Content-Type': 'application/json'}}));
      await data.put(manifestURL, new Response(body, {headers: {'Content-Type': 'application/json'}}));
    };
    await write();
    for (let tries = 0; tries < 3; tries++) {
      // Only another commit removes this tab's copy: a verified rollback, or a newer publication's prune. If that
      // happened between this tab's copy and main writes (Muse review of PR #241), the main copy now holds this
      // publication over theirs: unless the site serves this one, main goes back to the newest remaining copy.
      if (await readJSON(ownCopy)) break;
      if (await served()) { await write(); continue; }
      let standing = null;
      for (const url of await copies()) { const copy = await readJSON(url); if (standsOver(copy, standing)) standing = copy; }
      if (standing) await data.put(manifestURL, new Response(JSON.stringify(standing), {headers: {'Content-Type': 'application/json'}}));
      break;
    }
    // The main copy always holds the standing saved publication, whichever tab wrote last.
    const final = await settle(ownCopy, [previous, latest]);
    if (final?.published_at !== manifest.published_at) {
      // Another tab's publication stands; leave its files alone and take back only this tab's own bundle and
      // manifest copy, unless that publication describes the bundle too.
      const kept = await keepUnderNewer(final);
      if (locked && kept !== true && wroteTarget) await data.delete(target);
      await data.delete(ownCopy);
      return kept;
    }
    // This commit's own bundle was taken by another tab's cleanup while it saved: put it back (its bytes are verified).
    if (target && !(await data.match(target))) await data.put(target, new Response(loaded.bytes, {headers: stamped(manifest)}));
    if (locked) for (const url of await copies()) if (url !== ownCopy && olderPublication(await readJSON(url), manifest)) await data.delete(url);
    // A file saved for a newer publication is kept, unless this commit is the rollback that withdrew that publication.
    // Without Web Locks no saved bundle or evidence file is removed at all: another tab may be saving a newer
    // publication that lists the same checksum-named file for a rank it did not load, and its manifest can land after
    // any check made here (Muse review of PR #241 at 307c8db). Such files only take storage; which one is served is
    // decided by the standing manifest, and the next commit under Web Locks removes them.
    const keep = async url => {
      if (!locked) return true;
      let at; try { at = (await data.match(url))?.headers.get(PUBLISHED_HEADER); } catch { return true; }
      if (!(await savedForNewer(data, url, manifest))) return false;
      if (!withdrawn) return true;
      return !withdrawnHere(at);
    };
    for (const url of saved) if (savedBracket(url) === bracket && url !== bundleURL && !(await keep(url))) await data.delete(url);
    // Evidence saved for an older publication of this rank is removed with it.
    const current = new Set([entry.projection?.guide, entry.projection?.catalog, entry.projection?.history, entry.projection?.shared, ...Object.values(entry.projection?.heroes || {})].filter(Boolean).map(p => siteURL(p.url)));
    for (const url of saved) if (evidenceBracket(url) === bracket && !current.has(url) && !(await keep(url))) await data.delete(url);
    return true;
  }
  // ---- Evidence annexes (audit item 11). The core holds everything the engine and the main screens read; display-only
  // evidence is fetched when a view needs it, verified by its checksum, and merged in place. Merging can never change
  // an engine result (tests/projection.test.cjs), so the page only redraws to show the evidence.
  site.annex = {full: false, loaded: new Set(), failed: new Map(), pending: new Map()};
  function annexReset(full) { site.annex = {full, loaded: new Set(), failed: new Map(), pending: new Map()}; }
  const NAMED_PARTS = ['guide', 'catalog', 'history', 'shared'];
  function annexPart(kind, key) {
    const p = site.loadedEntry?.projection;
    if (!p || site.annex.full) return null;
    if (kind === 'catalog' || kind === 'history') return p[kind] || p.shared || null;
    return NAMED_PARTS.includes(kind) ? p[kind] || null : p.heroes?.[key] || null;
  }
  annexId = function (kind, key) {
    if ((kind === 'catalog' || kind === 'history') && !site.loadedEntry?.projection?.[kind]) return 'shared';
    return NAMED_PARTS.includes(kind) ? kind : 'hero:' + key;
  };
  async function verifiedJSON(part, signal, mismatch = 'Published evidence checksum did not match') {
    const response = await getJSON(siteURL(part.url), signal), bytes = await response.arrayBuffer();
    if (!globalThis.crypto?.subtle) throw Error('This shared site requires HTTPS to verify its data');
    const hash = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), b => b.toString(16).padStart(2, '0')).join('');
    if (hash !== part.sha256) throw Error(mismatch);
    return {bytes, value: MetaProjection.decode(JSON.parse(new TextDecoder().decode(bytes)))};
  }
  // A link the browser reports as slow (2G/3G, or Data Saver on). Browsers without the report count as fast.
  function slowLink() { const c = navigator.connection; return !!c && (c.saveData === true || /^(slow-2g|2g|3g)$/.test(c.effectiveType || '')); }
  function portraitsFirst() {
    if (!companionMedia.matches || S.route !== 'meta' || !slowLink()) return Promise.resolve();
    const pending = [...document.querySelectorAll('#main img')].filter(img => !img.complete && img.getBoundingClientRect().top < innerHeight);
    if (!pending.length) return Promise.resolve();
    const loaded = Promise.all(pending.map(img => new Promise(done => { img.addEventListener('load', done, {once: true}); img.addEventListener('error', done, {once: true}); })));
    return Promise.race([loaded, new Promise(done => setTimeout(done, 1500))]);
  }
  function loadAnnex(kind, key) {
    const part = annexPart(kind, key), id = annexId(kind, key);
    if (!part || site.annex.loaded.has(id)) return Promise.resolve('loaded');
    if (site.annex.pending.has(id)) return site.annex.pending.get(id);
    const raw = site.originalBundle, annex = site.annex, controller = new AbortController(), timer = setTimeout(() => controller.abort(), 45000);
    const promise = (async () => {
      const {bytes, value} = await verifiedJSON(part, controller.signal);
      if (site.originalBundle !== raw || site.annex !== annex) { redrawForAnnex('*'); return 'stale'; }   // another publication was loaded meanwhile
      MetaProjection.merge(raw, value);
      annex.loaded.add(id); annex.failed.delete(id);
      // 2.53.0 (QF4): only the guide changes what the engine reads. The other files are display-only and merge in
      // place (objects keep their identity), so the engine keeps its memoised answers.
      B = displayedBundle(raw, site.loadedEntry); if (id === 'guide') E = MetaEngine.create(B, GRADES);
      // The guide redraws at once and is saved before this resolves: the first check waits for it, so 'up to date'
      // means every screen can open and the guide is available offline. Evidence files share one batched redraw.
      if (id === 'guide') { requestRedraw(true); refreshDialog(new Set([id])); await saveEvidence(part.url, bytes); }
      else { saveEvidence(part.url, bytes); redrawForAnnex(id); }
      return 'loaded';
    })().catch(error => {
      if (site.originalBundle !== raw || site.annex !== annex) { redrawForAnnex('*'); return 'stale'; }
      const offline = !navigator.onLine || connectionLost, gone = /HTTP 404/.test(error.message);
      annex.failed.set(id, offline ? 'it is not saved on this device yet and downloads when you are online'
        : gone ? 'the website was updated after this page loaded'
        : controller.signal.aborted ? 'the download timed out' : error.message);
      // A deploy replaces every evidence file: check for the new publication, at most once a minute. The check does
      // not clear this failure; a new publication starts afresh, and Reload latest data retries.
      if (gone && !offline) checkAfterRedeploy();
      redrawForAnnex(id);
      return 'failed';
    }).finally(() => { clearTimeout(timer); if (annex.pending.get(id) === promise) annex.pending.delete(id); });
    annex.pending.set(id, promise);
    return promise;
  }
  function checkAfterRedeploy() {
    if (Date.now() - (site.goneCheckAt || 0) <= 60000) return;
    if (site.controller) { site.goneCheckQueued = true; return; }   // runs when the current check finishes
    site.goneCheckAt = Date.now(); site.goneCheckQueued = false; checkPublication();
  }
  // An open dialog waiting for (or showing a failure of) an evidence file that changed state is rebuilt in place (the page
  // redraw does not reach dialogs), keeping its open sections and scroll position. Other arrivals leave it alone.
  function refreshDialog(changed) {
    const dialog = $('#detail'), body = $('#detail-body');
    if (!detailRefresh || !B || !dialog?.open) return;
    const waiting = [...body.querySelectorAll('[data-annex]')].map(el => el.dataset.annex);
    if (!waiting.some(id => changed.has('*') || changed.has(id))) return;
    rebuildDialog();
  }
  // Rebuilds the open dialog in place. Sections are matched by summary text and occurrence (the third "Reviewed
  // replacement" stays the third); focus returns to the same control, matched by id, data attributes or text and by its
  // position among controls that match the same way, or to the dialog itself when that control is gone.
  function rebuildDialog() {
    const dialog = $('#detail'), body = $('#detail-body');
    const sections = () => { const n = {}; return [...body.querySelectorAll('details > summary')].map(s => ({s, id: s.textContent + '\u0000' + (n[s.textContent] = (n[s.textContent] || 0) + 1)})); };
    const controls = () => [...dialog.querySelectorAll('button, summary, a[href], select, input, [tabindex]')];
    const key = el => el.id ? '#' + el.id : el.tagName + '|' + [...el.attributes].filter(a => a.name.startsWith('data-')).map(a => a.name + '=' + a.value).join('&') + '|' + el.textContent.trim().slice(0, 80);
    const open = new Set(sections().filter(x => x.s.parentElement.open).map(x => x.id)), top = dialog.scrollTop;
    const active = dialog.contains(document.activeElement) && document.activeElement !== dialog ? document.activeElement : null;
    const focused = active ? key(active) : null, peers = focused ? controls().filter(el => key(el) === focused) : [], index = peers.indexOf(active);
    detailRefresh();
    site.dialogStatus = B ? definitionReviewStatus() : '';
    sections().forEach(x => { if (open.has(x.id)) x.s.parentElement.open = true; });
    dialog.scrollTop = top;
    if (focused && !dialog.contains(document.activeElement)) {
      const same = controls().filter(el => key(el) === focused), target = same.length === peers.length && index >= 0 ? same[index] : null;
      if (target) target.focus({preventScroll: true});
      else { if (!dialog.hasAttribute('tabindex')) dialog.setAttribute('tabindex', '-1'); dialog.focus({preventScroll: true}); }
    }
  }
  // Evidence files that arrive together (the desktop Builds page asks for one per hero) share one redraw.
  let annexRedraw = 0, annexChanged = new Set();
  function redrawForAnnex(id = '*') {
    annexChanged.add(id);
    if (!annexRedraw) annexRedraw = setTimeout(() => { const changed = annexChanged; annexChanged = new Set(); annexRedraw = 0; requestRedraw(true); refreshDialog(changed); }, 50);
  }
  // 'loaded' (or nothing was moved out for this view), 'loading' or 'failed'; asking starts the download.
  annexState = function (kind, key) {
    const part = annexPart(kind, key), id = annexId(kind, key);
    if (!part || site.annex.loaded.has(id)) return 'loaded';
    if (site.annex.failed.has(id)) return 'failed';
    loadAnnex(kind, key);
    return 'loading';
  };
  annexProblem = function (kind, key) { return site.annex.failed.get(annexId(kind, key)) || ''; };
  retryAnnex = function (id) { if (!site.annex?.failed?.has(id)) return; site.annex.failed.delete(id); requestRedraw(true); refreshDialog(new Set([id])); };
  // The state of one evidence file by its id, for announcements; unlike annexState it never starts a download.
  annexPhase = function (id) {
    const part = NAMED_PARTS.includes(id) ? annexPart(id) : annexPart('hero', id.slice(5));
    return !part || site.annex.loaded.has(id) ? 'loaded' : site.annex.failed.has(id) ? 'failed' : 'loading';
  };
  requestAnnex = function (kind, key) { return loadAnnex(kind, key); };
  // 2.38.0: a version 2 core holds what the phone's first screen reads (Meta and More). Every other screen waits for
  // the guide, which is fetched as soon as the first screen is drawn (projection.py). Local and exported pages have
  // no projection, so nothing waits there.
  guideGate = function () {
    if (!annexPart('guide') || site.annex.loaded.has('guide')) return '';
    if (['meta', 'more'].includes(S.route) && (S.route === 'more' || companionMedia.matches)) return '';
    const state = annexState('guide');
    return state === 'failed' ? `<div class="annex-failed" data-annex="guide">${note('Hero and build data could not be loaded (' + esc(annexProblem('guide')) + ').' + annexRetry() + ' The Meta list still works.', true)}</div>`
      : '<div class="note annex-loading" data-annex="guide" role="status">Loading hero and build data…</div>';
  };
  // Views that read display-only evidence are guarded in ui.js (annexGuard, annexHTML); dialogs refresh through detail().
  async function saveEvidence(url, bytes) {
    try { if (globalThis.caches && !connectionLost) await (await caches.open(DATA_CACHE)).put(siteURL(url), new Response(bytes, {headers: stamped(site.manifest)})); }
    catch { /* offline copies of evidence are optional; the view works online */ }
  }
  function displayedBundle(raw, entry) {
    if (site.manifest?.patch_check?.status === 'failed') return {...raw, recommendation_context: {status:'withheld',reason:'The latest official patch check failed. Saved observations remain inspectable; automatic role comparisons await verification.'}, guidance: {...raw.guidance, status: 'needs verification: latest official patch check failed'}};
    if (!publicationChanged(entry)) return raw;
    // Preserve original source observations. Only the review-status overlay changes.
    return {...raw, recommendation_context: {status:'withheld',reason:'Official patch or hotfix content changed after this collection. Saved observations remain inspectable; automatic role comparisons await the new data.'}, guidance: {...raw.guidance, status: 'needs review: official patch content changed since collection'}};
  }
  // Evidence redraws use the shared rule in ui.js (redrawForEvidence): never while typing or mid-click, never lost.
  async function checkPublication(retryEvidence = false) {
    const sequence = ++site.sequence, requested = S.bracket;
    // Reload latest data (and the connection coming back) retries evidence that failed to load; automatic checks do not.
    const retry = retryEvidence === true && !!site.annex?.failed?.size, retried = retry ? [...site.annex.failed.keys()] : [];   // grows if the connection is back
    let dialogRefreshed = false;
    if (retry) {
      // Files the site no longer has (404 after a redeploy) are not asked for again until the new publication is known.
      const gone = new Set([...site.annex.failed].filter(([, reason]) => /website was updated/.test(reason)).map(([id]) => id));
      site.annex.failed.clear();
      try { refreshDialog(new Set(retried.filter(id => !gone.has(id)))); } catch (error) { console.warn('Dialog refresh failed:', error); }
    }
    site.controller?.abort();
    const controller = new AbortController(); site.controller = controller;
    const timeout = setTimeout(() => controller.abort(), 45000);
    latestStatus = {busy: true, message: 'Checking the latest ' + requested + ' publication…'}; chrome();
    try {
      const manifestResponse = await getJSON(siteURL(APP_CONFIG.manifest), controller.signal);
      const wasLost = connectionLost;
      connectionLost = manifestResponse.headers.get('X-Predecessor-Cache') === 'offline';
      if (wasLost && !connectionLost && site.annex?.failed?.size) { retried.push(...site.annex.failed.keys()); site.annex.failed.clear(); }
      const manifest = await manifestResponse.json();
      noteServed(manifest, manifestResponse);
      validateManifest(manifest);
      if (sequence !== site.sequence || requested !== S.bracket) return;
      site.manifest = manifest;
      observeAppRelease(manifest, manifestResponse);
      globalThis.publishedCohorts = manifest.cohorts;   // read-only reference for the strategy review packet
      const entry = manifest.cohorts[requested];
      const errs = [...(entry?.last_attempt?.errors || [])];
      if (manifest.patch_check?.status === 'failed') errs.push({source: 'Official patch check', severity: 'error', detail: manifest.patch_check.error || 'Official patch check failed'});
      if (!entry || entry.status !== 'available') {
        B = null; E = MetaEngine.create(null); site.originalBundle = null; site.loadedEntry = null; revision = 0;
        latestStatus = {busy: false, errors: errs, message: 'No successful ' + requested + ' publication yet. Choose another bracket; missing samples are not estimated.'}; render(); return;
      }
      let raw = site.originalBundle;
      if (!raw || raw.bracket.segment !== requested || revision !== entry.sha256 || site.loadedEntry?.projection?.core?.sha256 !== entry.projection?.core?.sha256) raw = await fetchBundle(entry, requested, controller.signal);
      if (sequence !== site.sequence || requested !== S.bracket) return;
      const next = displayedBundle(raw, entry);
      const dataChanged = revision !== entry.sha256 || raw !== site.originalBundle, changed = dataChanged || B?.guidance?.status !== next.guidance?.status;
      // Bundle, revision and engine change together, so the page never ranks from another publication than it shows.
      if (raw !== site.originalBundle) annexReset(!!site.verifiedBytes && site.verifiedBytes.url === entry.url);   // a full bundle already holds every annex
      site.originalBundle = raw; site.loadedEntry = entry; site.checkFailed = false;
      B = next; revision = entry.sha256;
      if (changed) E = MetaEngine.create(B, GRADES);
      if (publicationBytes(entry, site.verifiedBytes?.url)) site.loadedBytes = site.verifiedBytes;
      site.verifiedBytes = null;
      if (site.loadedBytes && !publicationBytes(entry, site.loadedBytes.url)) site.loadedBytes = null;
      const verified = site.loadedBytes || null;   // {url, bytes}, kept until the offline copy is saved, so a failed save is retried
      const coreUnavailable=entry.health?.core_statistics?.status==='unavailable';
      latestStatus = {busy: true, errors: errs, health: entry.health || (entry.saved_copy ? null : manifest.health), checkedAt: new Date().toISOString(), message: (entry.collection_status==='partial'&&coreUnavailable?'Required source incomplete · ':entry.last_attempt?.status && !['ok','partial'].includes(entry.last_attempt.status)?'Latest collection failed · saved ':'Published ') + entry.label + ' · assembled ' + date(B.generated_at) + '.'};
      if (connectionLost) latestStatus.message = 'Connection unavailable · saved publication. ' + latestStatus.message;
      // New data redraws at once; a changed overlay on the same data (a failed or recovered patch check) waits for typing to end.
      site.lastCheck = Date.now(); if (dataChanged) { requestRedraw(true); refreshDialog(new Set(['*'])); dialogRefreshed = true; checkSharedPlan(); } else if (retried.length) { requestRedraw(true); refreshDialog(new Set(retried)); dialogRefreshed = true; } else redrawForEvidence();
      // The new data is already shown; the check itself completes once the offline copy is saved (or after ten
      // seconds, when saving continues in the background), so 'up to date' also means 'available offline'.
      // The guide follows the first screen at once; the check stays busy until it arrives, so 'up to date' also means
      // every screen can open (capped by the same ten seconds).
      // 2.52.0 (speed): on a slow link the phone's Meta screen lets its visible portraits load first (at most 1.5 s);
      // the guide used to fill the link and hold them back for seconds. A fast link starts the guide at once. Any
      // screen that needs the guide sooner asks for it itself (guideGate). Probe QF3.
      const guide = annexPart('guide') ? portraitsFirst().then(() => loadAnnex('guide')) : null;
      await Promise.race([Promise.all([commitPublication(manifest, requested, entry, verified), guide]), new Promise(resolve => setTimeout(resolve, 10000))]);
      if (sequence !== site.sequence || requested !== S.bracket) return;
      latestStatus.busy = false;
      if (site.offlineProblem) latestStatus.message += ' ' + site.offlineProblem;
      chrome();
    } catch (error) {
      if (sequence !== site.sequence || requested !== S.bracket) return;
      site.checkFailed = true;
      if (site.originalBundle) { const next = displayedBundle(site.originalBundle, site.loadedEntry), overlay = v => [v?.guidance?.status, v?.recommendation_context?.status].join('|');
        if (overlay(next) !== overlay(B)) E = MetaEngine.create(next, GRADES); B = next; }
      const savedHere = !B && (!navigator.onLine || connectionLost) ? await savedOnThisDevice(requested) : null;
      if (sequence !== site.sequence || requested !== S.bracket) return;
      latestStatus = {busy: false, checkedAt: new Date().toISOString(), message: 'Update check failed. ' + (B ? 'The last loaded data remains usable.' : savedHere?.saved ? (savedHere.worker ? 'A copy of this rank is saved on this device. Reload the page to open it.' : 'A copy of this rank is saved on this device, but offline support is not active in this browser, so it cannot be opened while offline.') : savedHere ? (savedHere.worker ? 'This rank is not saved on this device. Open it once while online to keep it for offline use.' : 'This rank is not saved on this device, and offline support is not active in this browser.') : 'No data has loaded yet.'), errors: [{source: 'Shared website', severity: 'error', detail: controller.signal.aborted ? 'The publication request timed out. Try Reload latest data again.' : error.message}]};
      redrawForEvidence();
    } finally {
      clearTimeout(timeout);
      // Failures cleared by this check are never left on an open dialog, whichever way the check ended.
      if (retried.length && !dialogRefreshed) try { refreshDialog(new Set(retried)); } catch (error) { console.warn('Dialog refresh failed:', error); }
      if (sequence === site.sequence) { site.controller = null; if (site.goneCheckQueued) setTimeout(checkAfterRedeploy, 0); }
    }
  }
  async function exportSnapshot() {
    if (!B) return;
    const bracket = S.bracket, missing = [], entry = site.loadedEntry, controller = new AbortController(), timer = setTimeout(() => controller.abort(), 60000);
    let full = null;
    if (entry?.projection && !site.annex.full) try {
      try { full = displayedBundle(await fetchBundle({...entry, projection: null}, bracket, controller.signal, false), entry); }
      catch {
        // Offline, or the full bundle is gone: assemble the core with every evidence file that can still be
        // verified (saved ones are served offline), and say in the snapshot how many are missing.
        const raw = site.originalBundle, copy = structuredClone(raw), parts = [...NAMED_PARTS.filter(name => entry.projection[name]).map(name => [name, entry.projection[name]]), ...Object.entries(entry.projection.heroes || {}).map(([slug, part]) => ['hero:' + slug, part])];
        const assembly = new AbortController(), limit = setTimeout(() => assembly.abort(), 60000);
        try {
          for (const [id, part] of parts) {
            try { MetaProjection.merge(copy, (await verifiedJSON(part, assembly.signal)).value); } catch { missing.push(id); }
          }
        } finally { clearTimeout(limit); }
        if (site.originalBundle !== raw) throw Error('Another publication was loaded while exporting. Export again.');
        if (missing.includes('guide')) throw Error('Hero and build data is not saved on this device yet. Export again when you are online.');
        full = displayedBundle(copy, entry);
        if (missing.length) toast('The snapshot was saved without ' + missing.length + ' detailed evidence files; it says so when opened.');
      }
    } finally { clearTimeout(timer); }
    const root = exportShell.cloneNode(true), script = [...root.querySelectorAll('script')].find(s => s.textContent.startsWith('const INITIAL_BUNDLE='));
    if (!script?.textContent.startsWith('const INITIAL_BUNDLE=')) throw Error('Export template changed; cannot create a safe snapshot');
    const encode = value => JSON.stringify(value).replace(/</g, '\\u003c').replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029');
    script.textContent = 'const INITIAL_BUNDLE=' + encode(full || B) + '; const APP_CONFIG=' + encode({mode:'export',tool_version:APP_CONFIG.tool_version,...(missing.length ? {missing_evidence: missing.length, missing_parts: missing} : {})}) + ';';
    root.querySelectorAll('link[rel="manifest"],link[rel="apple-touch-icon"],link[rel="icon"]').forEach(link => link.remove());
    root.querySelectorAll('dialog[open]').forEach(d => d.removeAttribute('open'));
    const blob = new Blob(['<!doctype html>\n', root.outerHTML], {type:'text/html;charset=utf-8'});
    const url = URL.createObjectURL(blob), a = document.createElement('a');
    a.href = url; a.download = 'Predecessor Meta - ' + bracket + '.html'; a.click(); setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  document.addEventListener('click', event => {
    const id = event.target.closest('button')?.id;
    if (!['refresh','export','more-export','install-app'].includes(id)) return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (id === 'refresh') checkPublication(true);
    else if (id === 'install-app') installSharedApp().catch(error => toast(error.message));
    else exportSnapshot().catch(error => toast(error.message));
  }, true);
  document.addEventListener('change', async event => {
    const el = event.target;
    if (!['bracket','compare-bracket'].includes(el.id)) return;
    event.stopImmediatePropagation();
    if (el.id === 'bracket') {
      if (!allowed.includes(el.value)) return;
      S.bracket = el.value; save(); B = null; E = MetaEngine.create(null); revision = 0; site.originalBundle = null; site.loadedEntry = null; comparison = null;
      // Rank is a data selection, not a request to leave the current destination or Plan stage.
      render(); await checkPublication();
    } else {
      const choice = site.comparisonChoice = (site.comparisonChoice || 0) + 1;
      if (!el.value) return;
      const selected = el.value, requested = S.bracket, entry = site.manifest?.cohorts?.[selected];
      if (!entry || entry.status !== 'available') { comparison = null; $('#comparison-output').innerHTML = note('No successful publication for this bracket yet. Samples are not inferred.'); return; }
      const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 45000);
      try {
        const bundle = await fetchBundle(entry, selected, controller.signal, false);
        if (S.bracket !== requested || site.comparisonChoice !== choice) return;
        comparison = {bracket: selected, bundle};
        if ($('#compare-bracket')) $('#compare-bracket').value = selected;
        if ($('#comparison-output')) $('#comparison-output').innerHTML = comparisonHTML();
      } catch (error) { if (site.comparisonChoice === choice) toast(error.message); } finally { clearTimeout(timer); }
    }
  }, true);
  // 2.43.0 freshness: a new publication reaches an app that opens or returns within a minute. Returning (visible, focus,
  // back-forward cache) checks when the last check is over 15 s old; an open, visible tab checks every 5 min. The
  // manifest is small and fetched no-store; the page redraws only when the data changed.
  const RETURN_CHECK_MS = 15000, OPEN_TAB_CHECK_MS = 300000;
  const returnCheck = () => { if (navigator.onLine && Date.now()-site.lastCheck > RETURN_CHECK_MS && !site.controller) checkPublication(); };
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') returnCheck(); });
  window.addEventListener('pageshow', event => { if (event.persisted) returnCheck(); });
  window.addEventListener('focus', returnCheck);
  window.addEventListener('online', () => checkPublication(true));
  setInterval(() => { if (document.visibilityState === 'visible' && navigator.onLine && !site.controller) checkPublication(); }, OPEN_TAB_CHECK_MS);
  // Evidence ages even when no check succeeds (for example offline): re-evaluate it every five minutes.
  setInterval(() => { if (B && document.visibilityState === 'visible' && !site.controller) redrawForEvidence(); }, 300000);
  // Defer until the existing UI startup has created its shell.
  syncInstallButton();
  setTimeout(checkPublication, 0);
}
