// Rank-aware presentation shared by the website and its standalone exports.
// Uses the selected bundle only; never changes observations or extends an authored review's scope.
if (APP_CONFIG.mode === 'static' || APP_CONFIG.mode === 'export') {
  const rankOriginal = {chrome, metaView, metaTierButton, metaDecisionHTML, rolePriorityHTML,
    metaReviewMethod, buildsPageView, heroView, guidanceView, libraryView, changesView, dataView, recommendationEvidenceHTML};
  isMaterialError = e => e?.severity === 'error' && !/^Pred\.gg(?: |$)/.test(e.source || '');   // optional Pred.gg is not a required source
  function selectedRankLabel() { return B?.scoped_statistics?.bracket_label || B?.bracket?.label || 'Rank unavailable'; }
  function matchingRankReview() {
    const review = B?.guidance?.meta_review;
    return !!review && review.bracket === B.bracket?.segment && review.bracket_label === (review.sample_source === 'statz' ? B.bracket?.label : B.scoped_statistics?.bracket_label);
  }
  function rankEvidenceNote() {
    if (!B) return '';
    const reference = B.guidance?.meta_review?.bracket_label;
    return `<div class="note rank-evidence"><strong>Selected rank: ${esc(selectedRankLabel())}</strong> · Each observation identifies its own source and dataset. Broader Statz data is not an exact-patch Pred.gg cohort; kit-based recommendations have no rank-specific win rate.${reference && !matchingRankReview() ? ` The authored tier review covers ${esc(reference)} and is reference advice here.` : ''}</div>`;
  }
  chrome = function() {
    rankOriginal.chrome();
    if (!B || matchingRankReview() || !B.guidance?.meta_review) return;
    const cell = $('#patch-strip .patch-cell:last-child');
    const reference = B.guidance.meta_review.bracket_label;
    if (cell) cell.innerHTML = `<div><small>Guidance · ${esc(reference)} only</small><strong>${esc(B.guidance.patch ? 'v'+B.guidance.patch : 'Not reviewed')}</strong></div><span class="status-pill" title="${esc('The authored tiers cover '+reference+'; they do not cover '+selectedRankLabel()+'.')}">${esc(B.guidance.status || 'Needs review')}</span>`;
  };
  rolePriorityHTML = function() { return matchingRankReview() ? rankOriginal.rolePriorityHTML() : ''; };
  metaTierButton = function(slug, role) {
    if (matchingRankReview()) return rankOriginal.metaTierButton(slug, role);
    // 2.45.0: this rank's own calculated tier; the Gold+ reference stays one tap away in its detail.
    const calc = calculatedTierButton(slug, role);
    if (calc) return calc;
    const review = E.metaReview(slug, role), why = calculatedTier(slug, role)?.status || 'No calculated tier';
    return review ? `<button class="quiet" data-meta-decision="${esc(slug+'|'+role)}">${esc(review.bracket)} reference<small>${esc(why)}</small></button>` : `<small>${esc(why)}</small>`;
  };
  metaDecisionHTML = function(slug, role) {
    return (matchingRankReview() ? '' : rankEvidenceNote()) + rankOriginal.metaDecisionHTML(slug, role);
  };
  metaView = function() {
    // Preserve the existing verified-patch gate and separately labelled Statz view.
    const uncollected = B?.scoped_statistics && !B.scoped_statistics.patch && !B.scoped_statistics.rows?.length && ['failed', 'unavailable'].includes(B.scoped_statistics.status);
    if (!B || matchingRankReview() || effectiveStatSource() === 'statz' || !B.scoped_statistics ||
        B.official?.status !== 'verified' || (!uncollected && B.scoped_statistics.patch !== B.official?.live?.version)) return rankOriginal.metaView();
    const c = B.scoped_statistics, label = selectedRankLabel();
    const rows = (c.rows || []).filter(r => r.role === S.role && name(r.slug).toLowerCase().includes(S.query.toLowerCase()));
    // No authored tier covers this cohort. Since 2.45.0 its tiers are calculated from its own sample; a row without one sorts last.
    if (!['hero','tier','matches','winRate'].includes(S.sort)) { S.sort = 'tier'; S.direction = 1; }
    const field = S.sort, direction = S.direction, value = r => field === 'hero' ? name(r.slug) : field === 'tier' ? TIER_ORDER[calculatedTier(r.slug, r.role)?.tier] ?? null : r[field];
    rows.sort((a,b) => {
      const x = value(a), y = value(b);
      if (x == null && y == null) return name(a.slug).localeCompare(name(b.slug));
      if (x == null) return 1; if (y == null) return -1;
      return (typeof x === 'string' ? x.localeCompare(y) : x-y) * direction || (field === 'tier' ? b.winRate - a.winRate : 0) || name(a.slug).localeCompare(name(b.slug));
    });
    const review = B.guidance?.meta_review;
    const counts = `<span>${esc(c.patch || 'Patch unavailable')} · Ranked · ${esc(label)} · ${rows.length} ${labels[S.role].toLowerCase()} entries</span><label><input id="full-metrics" type="checkbox" ${S.full?'checked':''}> Show wins & uncertainty</label>`;
    const table = 
      metaTableHTML(rows, {tier:true, tierLabel:'Calculated tier', rankTable:true, field, direction, emptyText: c.roles?.[S.role]?.error || 'No rows match this role and search.'}) +
      `<p class="source-line"><span>${link(c.roles?.[S.role]?.url, 'Pred.gg · '+label+' source')} · fetched ${esc(date(c.roles?.[S.role]?.fetched_at))}</span><span>Calculated tiers use ${esc(label)} games only; they are not reviewed judgments</span></p>`;
    const disc = typeof statzDiscontinuedMessage === 'function' ? statzDiscontinuedMessage(B, 'statz_tierlist') : '';
    const aside = `<aside class="meta-aside">${review ? `<details class="rank-reference"><summary>Separate authored reference · ${esc(review.bracket_label)} tiers and working pool</summary><div class="detail-content"><p>The written tier review was made for ${esc(review.bracket_label)}. It has not been re-reviewed for ${esc(label)}; the table uses ${esc(label)} statistics. Kit and build reasoning remains available on hero pages.</p>${rankOriginal.rolePriorityHTML()}${rankOriginal.metaReviewMethod()}</div></details>` : ''}<details><summary>Statistics source</summary><div class="detail-content"><p class="muted">Pred.gg supplies the exact current-patch cohort for ${esc(label)}. ${disc ? esc(disc) + ' ' : 'The Statz view shows its broader dataset with tier grades; '}The two are never pooled.</p>${statisticsSelectorHTML()}</div></details><p class="footer">Samples under 100 games are exploratory. ${esc(c.scope_note || '')}</p></aside>`;
    return head('Meta · '+label, label+' meta', esc(label)+' tiers are calculated from its own role samples. Sort by tier, win rate or games, then open a hero for partners, builds and counters.') +
      metaToolbarHTML(counts) +
      (disc ? note(esc(disc) + ' ' + paragonPredMetaNote(), true) : '') +
      (c.status === 'unconfirmed' && typeof unconfirmedRankText === 'function' ? note(unconfirmedRankText(c), true) : c.status !== 'ok' ? note('Current-patch source '+esc(c.status || 'not collected')+'. Available rows retain their own sample; no other rank is substituted.',true) : '') +
      `<div class="meta-layout"><div>${table}</div>${aside}</div>`;
  };
  buildsPageView = function() { return rankEvidenceNote() + rankOriginal.buildsPageView(); };
  // 2.55.0 (UI3): on the hero page the rank note sits inside the role-statistics disclosure that heads the page
  // (one tap away, never removed), not as a second band over the plate.
  heroView = function() { return rankOriginal.heroView(); };
  recommendationEvidenceHTML = function() {
    const html = rankOriginal.recommendationEvidenceHTML(), note = rankEvidenceNote();
    if (S.route !== 'hero' || !note || !html.includes('<div class="detail-content">')) return html;
    return html.replace('<div class="detail-content">', '<div class="detail-content"><p class="rank-evidence">' + note.replace(/^<div class="note rank-evidence">|<\/div>$/g, '') + '</p>');
  };
  guidanceView = function() { return rankEvidenceNote() + rankOriginal.guidanceView(); };
  // 2.52.0: Items & loadouts has no rank-specific figures, so it carries no rank note.
  libraryView = function() { return rankOriginal.libraryView(); };
  changesView = function() { return rankEvidenceNote() + rankOriginal.changesView(); };
  dataView = function() { return rankEvidenceNote() + rankOriginal.dataView(); };
}
