// The offline saving code of the release before PR #241 (static_client.js at main 53b8cf6), kept byte for byte: a tab
// opened before an update goes on running it.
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
  async function commitPublication(manifest, bracket, entry, loaded) {
    if (!globalThis.caches || connectionLost) return;
    // One commit at a time across every open tab, so no tab writes a manifest from an outdated view of what is saved.
    const commit = () => commitNow(manifest, bracket, entry, loaded);
    try {
      const saved = await (navigator.locks?.request ? navigator.locks.request('predecessor-offline-commit', commit) : commit());
      if (saved === 'superseded') return;   // a newer check of this rank saves it
      if (saved) { site.offlineProblem = null; if (loaded && site.loadedBytes === loaded) site.loadedBytes = null; }
      else site.offlineProblem = 'This rank is not saved for offline use yet. Reload latest data while online to save it.';
    } catch (error) {
      site.offlineProblem = error?.name === 'QuotaExceededError' ? 'This device is out of storage for offline copies. The app still works online; free some space to keep ranks available offline.'
        : 'The offline copy could not be saved. The app still works online.';
    }
  }
  async function commitNow(manifest, bracket, entry, loaded) {
    const overtaken = () => S.bracket === bracket && !!site.loadedEntry && site.loadedEntry !== entry
      && (site.loadedEntry.sha256 !== entry.sha256 || site.loadedEntry.projection?.core?.sha256 !== entry.projection?.core?.sha256);
    if (overtaken()) return 'superseded';
    const data = await caches.open(DATA_CACHE), manifestURL = siteURL(APP_CONFIG.manifest);
    if (overtaken()) return 'superseded';
    // The bytes are stored at the address they were loaded from (the core, or the full bundle); the address
    // contains the checksum, so a copy already saved there holds these exact bytes.
    const target = loaded?.bytes && publicationBytes(entry, loaded.url) ? siteURL(loaded.url) : null;
    if (target && !(await data.match(target))) await data.put(target, new Response(loaded.bytes, {headers: {'Content-Type': 'application/json'}}));
    const saved = new Set((await data.keys()).map(key => key.url));
    const bundleURL = [target, entry.projection?.core?.url && siteURL(entry.projection.core.url), siteURL(entry.url)].find(url => url && saved.has(url));
    if (!bundleURL) return false;   // nothing verified is saved for this bracket, so there is nothing to describe
    let previous = null; try { previous = await (await data.match(manifestURL))?.json(); } catch { previous = null; }
    const has = value => value?.status === 'available' && /^[a-f0-9]{64}$/.test(value.sha256 || '') && typeof value.url === 'string' && (saved.has(savedURL(value)) || saved.has(siteURL(value.url)));
    const cohorts = {};
    for (const [key, value] of Object.entries(manifest.cohorts)) {
      const old = previous?.cohorts?.[key];
      // A bracket whose newest bundle is not saved keeps the entry for the bundle that IS saved, with its own dates.
      if (value.status !== 'available' || has(value)) { cohorts[key] = value; continue; }
      if (has(old)) { cohorts[key] = {...old, saved_copy: true}; continue; }
      cohorts[key] = value;
      const other = [...saved].find(url => fullBracket(url) === key);
      if (!other) continue;   // nothing is saved for this bracket; it stays as published
      try {
        // Saved by an earlier release and not described yet: describe it from the bundle itself. Its patch
        // signature is unknown, so it is treated as possibly out of date, never as current.
        const bundle = await (await data.match(other)).json(), digest = other.match(/-([a-f0-9]{64})\.json$/)[1];
        cohorts[key] = {label: value.label, status: 'available', sha256: digest, url: 'bundles/' + key + '-' + digest + '.json', generated_at: bundle.generated_at, source_signature: 'unverified-saved-copy', saved_copy: true,
          source_dates: Object.fromEntries(Object.entries(bundle.sources || {}).map(([k, v]) => [k, {status: v?.status, fetched_at: v?.fetched_at, ...(v?.discontinued_after_patch ? {discontinued_after_patch: v.discontinued_after_patch} : {})}]))};
      } catch { cohorts[key] = value; }
    }
    if (overtaken()) return 'superseded';
    await data.put(manifestURL, new Response(JSON.stringify({...manifest, cohorts}), {headers: {'Content-Type': 'application/json'}}));
    for (const url of saved) if (savedBracket(url) === bracket && url !== bundleURL) await data.delete(url);
    // Evidence saved for an older publication of this rank is removed with it.
    const current = new Set([entry.projection?.guide, entry.projection?.catalog, entry.projection?.history, entry.projection?.shared, ...Object.values(entry.projection?.heroes || {})].filter(Boolean).map(p => siteURL(p.url)));
    for (const url of saved) if (evidenceBracket(url) === bracket && !current.has(url)) await data.delete(url);
    return true;
  }
