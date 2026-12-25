"""Hourly freshness watchdog (freshness Phase 5, 2.46.0). Standard library only.

Reads the published manifest, the review queue index and its own saved state. It changes no data. For each missed
freshness target it names the problem, explains it and says when the next attempt is (docs/FRESHNESS-STATUS.md):

- a rank's core statistics or its Pred.gg cohort over 24 hours old;
- a failed or missing rank;
- a failed patch check;
- a publication not refreshed for 3 hours;
- a Windows collector quiet for more than 6 hours (it checks in every 3);
- a recheck queued for more than 24 hours (before 2.47.0: the current review packet due for more than 24 hours);
- a live site still running another app release than main 90 minutes after main last changed (2.57.0);
- manifest fields of the wrong type (clean_manifest): what they would say is unknown, so no alert closes on them and
  no refresh is requested.

A problem seen in two consecutive hourly checks gets one GitHub issue, kept up to date and closed when the problem
clears (.github/workflows/watchdog.yml). The watchdog asks publish.yml for a refresh only where the publisher's own
rules allow it: no pause, block or exhausted retry, no scheduled attempt within the hour, no wait for the Windows
collector, and at most one request every 6 hours and two a day. GitHub cannot read Pred.gg, so a stale Pred.gg cohort
or a quiet collector is reported, never "fixed" by a cloud collection. Every miss is recorded in automation-state
(watchdog.json) when it starts and when it clears.
"""
import argparse
import datetime as dt
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = 'https://gn45db4tjc-ship-it.github.io/predecessor-meta/'
CONFIG = json.loads((ROOT / 'free_hosting.json').read_text(encoding='utf-8'))
LIMITS = {
    'stats_hours': 24,              # target: no rank's core statistics over 24 hours
    'pred_hours': 24,               # the exact-patch Pred.gg cohort, collected by the Windows collector
    'collector_quiet_hours': 6,     # the collector checks in every 3 hours
    'publication_quiet_hours': 3,   # publish.yml runs every hour
    'queue_overdue_hours': 24,      # a due review packet waiting longer than a day
    'persist_minutes': 50,          # seen in two consecutive hourly checks before an issue or a refresh
    'cooldown_hours': 6,            # at most one refresh request every 6 hours
    'daily_refreshes': 2,           # and at most two a day
    'scheduled_within_hours': 1,    # a scheduled attempt this close is awaited
    'dispatch_memory_days': 7,
    'miss_log': 500,
    'release_grace_minutes': 90,    # a merge to main publishes in its push run of publish.yml; allow one queued run
}
LABEL = 'freshness-watchdog'
PROBLEMS = frozenset((           # every id check() can raise; an alert that could not be judged is never closed
    'site-unreachable', 'manifest-fields', 'release-behind', 'recovery-expired', 'rank-missing', 'stats-age', 'pred-age',
    'attempt-pred-only', 'attempt-failed', 'patch-check', 'publication-quiet', 'collector-quiet', 'queue-overdue'))
FUTURE_SLACK = dt.timedelta(minutes=5)
FURTHEST_PLAN = dt.timedelta(days=2)   # the publisher plans a day ahead at most; a retry due in 2099 would never be missed
MARKER = re.compile(r'<!-- watchdog:([a-z-]+) -->')


def utc(value):
    """An aware UTC datetime from an ISO string, or None."""
    if not value or not isinstance(value, str):
        return None
    # An offset that moves the time past year 1 or 9999 raises OverflowError, not ValueError (Codex verify of
    # PR #241, VERIFY-4 g: one such entry in the dispatch history stopped the watchdog).
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        when = (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)
        # Year 9999 is no real date, and adding an hour to it overflows in first_slot (VERIFY-7 g).
        return when if when.year < 9999 else None
    except (ValueError, OverflowError):
        return None


def past(value, now):
    """A time something happened, or None when it is unreadable or later than now (five minutes of clock difference
    allowed, as predecessor_meta.timestamp_age): a date in 2099 is no proof of freshness."""
    when = utc(value)
    return when if when is not None and when - now <= FUTURE_SLACK else None


def hours_since(value, now):
    when = past(value, now)
    return None if when is None else (now - when).total_seconds() / 3600


def when_text(value):
    when = utc(value)
    return when.strftime('%Y-%m-%d %H:%M UTC') if when else 'not scheduled'


# Every manifest field the watchdog reads, with its type. The manifest is checked against this once (clean_manifest),
# so no rule below meets a wrong type: three reviews of PR #241 in a row each found another field read unchecked.
TEXT, FLAG, COUNT, NUMBER, PAST, TIME, LIST, OBJECT = 'text', 'true or false', 'a count', 'a number', 'a past time', 'a planned time', 'a list', 'an object'
MANIFEST_FIELDS = {
    'published_at': PAST, 'last_full_attempt_at': PAST, 'next_expected_attempt_at': TIME, 'collection_paused_reason': TEXT,
    'source_pauses': OBJECT, 'cohorts': OBJECT,
    'app': {'version': TEXT},
    'patch_check': {'status': TEXT, 'checked_at': PAST},
    'required_retry': {'pending': FLAG, 'blocked': FLAG, 'attempts': COUNT, 'limit': COUNT, 'next_at': TIME},
    'local_collector': {'status': TEXT, 'checked_at': PAST},
    'recovery_expired': {'ranks': LIST, 'since': PAST, 'hold_hours': NUMBER, 'reason': TEXT},
}
COHORT_FIELDS = {
    'label': TEXT, 'status': TEXT, 'optional_pred_only': FLAG,
    'last_attempt': {'status': TEXT, 'errors': LIST},
    'health': {'core_statistics': {'status': TEXT, 'source': TEXT, 'updated_at': PAST}},
    'source_dates': {'statz_hero_pages': {'status': TEXT, 'fetched_at': PAST}, 'pred_scoped': {'status': TEXT, 'fetched_at': PAST}},
}


def _right_type(value, kind, now):
    if kind is TEXT:
        return isinstance(value, str)
    if kind is FLAG:
        return isinstance(value, bool)
    if kind is COUNT:
        return type(value) is int and value >= 0
    if kind is NUMBER:
        return type(value) in (int, float)
    if kind is PAST:
        return past(value, now) is not None
    if kind is TIME:
        when = utc(value)
        return when is not None and when - now <= FURTHEST_PLAN
    return isinstance(value, list if kind is LIST else dict)


def _clean_fields(value, fields, now, path, bad):
    """`value` with every field in `fields` of its declared type; a field of another type is left out and named in
    `bad`. A null field reads as absent."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        bad.append(path or 'the manifest')
        return {}
    clean = dict(value)
    for key, kind in fields.items():
        name = path + '.' + key if path else key
        if isinstance(kind, dict):
            clean[key] = _clean_fields(value.get(key), kind, now, name, bad)
        elif value.get(key) is None:
            clean.pop(key, None)
        elif not _right_type(value[key], kind, now):
            bad.append(name)
            clean.pop(key)
    return clean


def clean_manifest(manifest, now):
    """(manifest, bad): the live manifest with only usable fields, and the names of the fields that are not.

    A field of the wrong type, a time that is unreadable or in the future, and a missing field that render_site always
    writes and a refresh or an alert depends on are all unknown. Unknown is never healthy, never "no pause" and never
    "cleared": while `bad` is not empty, unknown_ids keeps every alert that was not raised, and refresh_decision asks
    for nothing."""
    bad = []
    clean = _clean_fields(manifest, MANIFEST_FIELDS, now, '', bad)
    if not isinstance(manifest, dict):
        return clean, bad or ['the manifest']
    missing = [k for k in ('cohorts', 'source_pauses', 'required_retry', 'next_expected_attempt_at') if manifest.get(k) is None]
    missing += [k for k in ('collection_paused_reason', 'local_collector') if k not in manifest]
    # An empty retry record means none was needed; a filled one names whether it is pending, blocked and used up.
    if clean['required_retry']:
        missing += ['required_retry.' + k for k in ('pending', 'blocked', 'attempts') if manifest['required_retry'].get(k) is None]
    # Written only when a hold expired, and then with its ranks; an empty record is not "no hold expired".
    expired = clean['recovery_expired']
    if 'recovery_expired' in manifest and not (expired.get('ranks') and all(isinstance(r, str) for r in expired['ranks'])):
        missing.append('recovery_expired.ranks'); expired.pop('ranks', None)
    cohorts = clean.get('cohorts') or {}
    clean['cohorts'] = {}
    for rank in CONFIG.get('brackets') or list(cohorts):
        if rank not in cohorts:
            continue   # a missing rank, which rank-missing names
        name = 'cohorts.' + str(rank)
        entry = _clean_fields(cohorts[rank], COHORT_FIELDS, now, name, bad)
        if cohorts[rank] is None:
            missing.append(name)
        elif isinstance(cohorts[rank], dict):
            if cohorts[rank].get('status') is None:
                missing.append(name + '.status')
            # An attempt that was never recorded is an empty object; one without a status says nothing.
            attempt = cohorts[rank].get('last_attempt')
            if entry.get('status') == 'available' and (attempt is None or (isinstance(attempt, dict) and attempt and attempt.get('status') is None)):
                missing.append(name + '.last_attempt' + ('' if attempt is None else '.status'))
        clean['cohorts'][rank] = entry
    return clean, bad + [m for m in dict.fromkeys(missing) if m not in bad]


def label(rank, cohort=None):
    return (cohort or {}).get('label') or rank.capitalize() + '+'


def daily_boundary(now):
    hour, minute = map(int, CONFIG['daily_utc'].split(':'))
    boundary = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return boundary if now >= boundary else boundary - dt.timedelta(days=1)


PUBLISH_MINUTE = 23   # publish.yml's hourly schedule ('23 * * * *')
RETRY_GRACE = dt.timedelta(minutes=90)   # the first hourly slot after a retry is eligible, plus a queued run


def retry_due(manifest):
    """When a pending required-source retry becomes eligible, or None. The publisher retries only once
    required_retry_hours have passed since the last full attempt (static_publish.py), so an attempt after next_at
    was set moves the real retry later (4 Nov 2026)."""
    retry = manifest.get('required_retry') or {}
    if not (retry.get('pending') and retry.get('next_at')):
        return None
    due, last = utc(retry['next_at']), utc(manifest.get('last_full_attempt_at'))
    if due and last:
        due = max(due, last + dt.timedelta(hours=float(CONFIG.get('required_retry_hours', 3))))
    return due


def first_slot(when):
    """The first hourly publish.yml run at or after `when`."""
    slot = when.replace(minute=PUBLISH_MINUTE, second=0, microsecond=0)
    return slot if slot >= when else slot + dt.timedelta(hours=1)


def retry_missed(manifest, now):
    """A pending retry whose first eligible hourly run has passed (plus a queued run) without a new attempt: the run
    was dropped or failed before it saved state, and nothing else would recover it (audit #239 F14)."""
    due = retry_due(manifest)
    return bool(due and now > first_slot(due) + RETRY_GRACE)


def next_scheduled(manifest, now=None):
    retry = manifest.get('required_retry') or {}
    if retry.get('pending') and retry.get('next_at'):
        due = retry_due(manifest)
        text = 'Next attempt: a required-source retry at ' + when_text(due.isoformat() if due else retry['next_at'])
        if due:
            text += ' (the first hourly run after it is at ' + when_text(first_slot(due).isoformat()) + ')'
            if now and retry_missed(manifest, now):
                text += '. That run has not happened; the watchdog may request a refresh'
        return text + '.'
    return 'Next scheduled attempt: ' + when_text(manifest.get('next_expected_attempt_at')) + '.'


def problem(pid, title, summary, details, next_attempt, refresh):
    return {'id': pid, 'title': title, 'summary': summary, 'details': details, 'next_attempt': next_attempt,
            'refresh': refresh}


def source_release(root=ROOT):
    """The app release main carries (predecessor_meta.VERSION, read as text) and when main last changed."""
    found = re.search(r'^VERSION = "([^"]+)"', (root / 'predecessor_meta.py').read_text(encoding='utf-8'), re.M)
    try:
        committed = subprocess.run(['git', '-C', str(root), 'log', '-1', '--format=%cI'], capture_output=True,
                                   text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        committed = ''
    return {'version': found.group(1) if found else None, 'committed_at': committed or None}


PRED_SOURCE = re.compile(r'Pred\.gg(?: .*|)')


def optional_pred_attempt(cohort, now):
    """Whether a cohort's last attempt missed only optional Pred.gg data (static_publish.optional_pred_only).

    The publisher also requires a fresh Statz update in the bundle, which the manifest's errors do not show, so
    render_site records its own answer as the cohort's `optional_pred_only` and that answer is used. A manifest
    published before the field existed is judged by its errors and its Statz date."""
    attempt = cohort.get('last_attempt') or {}
    errors = attempt.get('errors') or []
    if not (CONFIG.get('pred_optional') and attempt.get('status') == 'partial' and errors
            and all(isinstance(e, dict) and PRED_SOURCE.fullmatch(str(e.get('source', ''))) for e in errors)):
        return False
    if 'optional_pred_only' in cohort:
        return cohort['optional_pred_only']
    statz = (cohort.get('source_dates') or {}).get('statz_hero_pages') or {}
    age = hours_since(statz.get('fetched_at'), now)
    return statz.get('status') == 'discontinued' or (statz.get('status') == 'ok' and age is not None and age <= LIMITS['stats_hours'])


def check(manifest, review_index, now, release=None):
    """Every missed freshness target in this publication, as problems with a diagnosis and the next attempt.

    release: main's app version and last commit time (source_release()). When given, a live site that still runs
    another release once the grace period after main's last change has passed is a miss (2.57.0)."""
    if not isinstance(manifest, dict):
        return [problem('site-unreachable', 'The live manifest could not be read',
                        'The watchdog could not read manifest.json from the live site.',
                        ['Requested ' + SITE + 'manifest.json three times.'],
                        'Next attempt: the next hourly watchdog check.', False)]
    manifest, bad = clean_manifest(manifest, now)
    problems, cohorts = [], manifest['cohorts']
    ranks = CONFIG.get('brackets') or list(cohorts)

    if bad:
        problems.append(problem(
            'manifest-fields', 'The live manifest has fields the watchdog cannot read',
            'The live manifest was read, but %d field%s missing or of the wrong type.' % (len(bad), ' is' if len(bad) == 1 else 's are'),
            ['Unreadable: ' + ', '.join(bad[:20]) + ('' if len(bad) <= 20 else ' and %d more' % (len(bad) - 20)) + '.',
             'Until they are readable, no open alert is closed and no refresh is requested, because what they would say is unknown.'],
            'Next attempt: the next hourly publication run writes a new manifest (every hour at :23).', False))

    live = (manifest.get('app') or {}).get('version')
    if release and release.get('version') and live != release['version']:
        since = hours_since(release.get('committed_at'), now)
        if since is None or since * 60 >= LIMITS['release_grace_minutes']:
            problems.append(problem(
                'release-behind', 'The live site is not running the current release',
                'The live site runs %s; main has %s.' % (live or 'no recorded release', release['version']),
                ['main last changed %s; its push run of publish.yml normally publishes it within the hour.'
                 % when_text(release.get('committed_at')),
                 'Live manifest published %s. Check the latest publish.yml runs in Actions (build and deploy jobs).'
                 % when_text(manifest.get('published_at'))],
                'Next attempt: the next hourly publication run (every hour at :23) publishes main again.', False))

    # Will's decision of 28 Nov 2026 (PR #241): the publisher keeps its 24-hour recovery hold, and when the hold ends
    # with a rank still not restored or replaced it publishes anyway and names that rank here, so this alert opens.
    expired, alerted = manifest.get('recovery_expired') or {}, []
    if expired.get('ranks'):
        alerted = expired['ranks']
        named = 'the live manifest' if expired['ranks'] == ['*'] else ', '.join(str(r) for r in expired['ranks'])
        problems.append(problem(
            'recovery-expired', 'A rank the live site had is still missing after the recovery hold',
            'The %s-hour recovery hold ended with %s still not restored or replaced, so the site was published without it.'
            % (expired.get('hold_hours') or 24, named),
            ['Pending since %s. Reason recorded: %s' % (when_text(expired.get('since')), expired.get('reason') or 'none'),
             'Each publication run retries the restore from the live site; a fresh collection of the rank replaces it.'],
            'Next attempt: the next hourly publication run retries the restore.', False))

    missing = [r for r in ranks if (cohorts.get(r) or {}).get('status') != 'available']
    if missing:
        problems.append(problem(
            'rank-missing', 'A rank has no available publication',
            'No available publication for ' + ', '.join(label(r, cohorts.get(r)) for r in missing) + '.',
            [label(r, cohorts.get(r)) + ': ' + ('not in the manifest' if r not in cohorts
                                                 else 'status ' + str(cohorts[r].get('status'))) for r in missing],
            # A rank the expired recovery hold already names is alerted, never refreshed (Will's decision above; Codex
            # verify of PR #241, VERIFY-7 d). '*' names no rank, so it covers every missing one.
            next_scheduled(manifest, now), '*' not in alerted and any(r not in alerted for r in missing)))

    late, lines = [], []
    for rank in ranks:
        cohort = cohorts.get(rank)
        if not cohort or rank in missing:
            continue
        core = (cohort.get('health') or {}).get('core_statistics') or {}
        statz_date = ((cohort.get('source_dates') or {}).get('statz_hero_pages') or {})
        if core.get('status') == 'discontinued' or statz_date.get('status') == 'discontinued':
            continue
        source = core.get('source') or 'core statistics'
        updated = core.get('updated_at') or statz_date.get('fetched_at')
        age = hours_since(updated, now)
        if age is None or age > LIMITS['stats_hours']:
            late.append('%s (%s)' % (label(rank, cohort), 'no date' if age is None else '%.0f h' % age))
            lines.append('%s: %s %s (updated %s).' % (label(rank, cohort), source,
                                                    'has no date' if age is None else 'is %.1f hours old' % age, when_text(updated)))
    if late:
        problems.append(problem('stats-age', 'Rank statistics are over 24 hours old',
                                'Statistics older than 24 hours: ' + ', '.join(late) + '.', lines, next_scheduled(manifest, now), True))

    late, lines = [], []
    for rank in ranks:
        cohort = cohorts.get(rank)
        if not cohort or rank in missing:
            continue
        pred = (cohort.get('source_dates') or {}).get('pred_scoped') or {}
        age = hours_since(pred.get('fetched_at'), now)
        if pred.get('status') != 'ok' or age is None or age > LIMITS['pred_hours']:
            late.append(label(rank, cohort))
            lines.append('%s: Pred.gg cohort %s, fetched %s%s.' % (
                label(rank, cohort), pred.get('status') or 'missing', when_text(pred.get('fetched_at')),
                '' if age is None else ' (%.1f hours ago)' % age))
    if late:
        lines.append('Only the Windows collector can read Pred.gg; GitHub is blocked, so a cloud refresh cannot renew it. '
                     'The site falls back to the broader Statz dataset and labels it.')
        if (manifest.get('source_pauses') or {}).get('pred'):
            lines.append('Pred.gg collection is paused: ' + str(manifest['source_pauses']['pred']) + '.')
        problems.append(problem('pred-age', 'The Pred.gg cohort is not current',
                                'Pred.gg exact-patch cohort not current for: ' + ', '.join(late) + '.', lines,
                                "Next attempt: the Windows collector, if it is running. After a dropped Pred.gg connection "
                                'it tries again every few hours (up to ' + str(CONFIG.get('pred_retry_limit', 4)) +
                                ' times), then at its next daily run from ' + CONFIG['daily_utc'] + ' UTC.', False))

    failed = [(r, cohorts[r].get('last_attempt') or {}) for r in ranks
              if r in cohorts and r not in missing and (cohorts[r].get('last_attempt') or {}).get('status') not in (None, 'ok')]
    # A partial attempt whose only errors are optional Pred.gg sources is the publisher's optional_pred_only: GitHub
    # cannot read Pred.gg, so a cloud collection cannot fix it and must not be requested (audit #239 F13).
    optional = [(r, a) for r, a in failed if optional_pred_attempt(cohorts[r], now)]
    failed = [(r, a) for r, a in failed if not optional_pred_attempt(cohorts[r], now)]
    if optional:
        problems.append(problem(
            'attempt-pred-only', "A rank's last attempt missed only optional Pred.gg data",
            'Optional Pred.gg data missing from the last attempt for ' + ', '.join(label(r, cohorts[r]) for r, _ in optional) + '.',
            ['%s: %s at %s: %s' % (label(r, cohorts[r]), a.get('status'), when_text(a.get('at')),
                                   '; '.join(str(e) for e in a.get('errors') or [])) for r, a in optional] +
            ['Required sources validated. Only the Windows collector reads Pred.gg, so no cloud refresh is requested for this.'],
            "Next attempt: the Windows collector's next run, or the next daily collection.", False))
    if failed:
        problems.append(problem(
            'attempt-failed', "A rank's last collection attempt did not finish",
            'Last attempt not ok for ' + ', '.join(label(r, cohorts[r]) for r, _ in failed) + '.',
            ['%s: %s at %s%s' % (label(r, cohorts[r]), a.get('status'), when_text(a.get('at')),
                                 (': ' + '; '.join(str(e) for e in a.get('errors') or [])) if a.get('errors') else '')
             for r, a in failed], next_scheduled(manifest, now), True))

    patch = manifest.get('patch_check') or {}
    if patch.get('status') != 'verified':
        problems.append(problem(
            'patch-check', 'The official patch check failed',
            'The live patch check is ' + str(patch.get('status') or 'missing') + '.',
            ['Checked %s%s.' % (when_text(patch.get('checked_at')), (': ' + str(patch['error'])) if patch.get('error') else '')],
            'Next attempt: the next hourly publication run (every hour at :23).', False))

    age = hours_since(manifest.get('published_at'), now)
    if age is None or age > LIMITS['publication_quiet_hours']:
        problems.append(problem(
            'publication-quiet', 'The site has not been republished for over 3 hours',
            'Last publication ' + ('has no date' if age is None else '%.1f hours ago' % age) + '.',
            ['publish.yml runs every hour; check its recent runs in Actions. Published ' + when_text(manifest.get('published_at')) + '.'],
            'Next attempt: the next hourly publication run (every hour at :23).', False))

    collector = manifest.get('local_collector') or {}
    age = hours_since(collector.get('checked_at'), now)
    if age is None or age > LIMITS['collector_quiet_hours']:
        problems.append(problem(
            'collector-quiet', 'The Windows collector has gone quiet',
            'No Windows collector check-in for ' + ('an unknown time' if age is None else '%.1f hours' % age) + '.',
            ['Last check-in %s (status %s). It checks in every 3 hours while it runs.' % (
                when_text(collector.get('checked_at')), collector.get('status') or 'unknown'),
             'It starts at sign-in from the Startup shortcut "Predecessor Meta Updater" (Win+R, shell:startup).',
             'This alert stays after Pred.gg API access works: the PC remains the fallback.'],
            'Next attempt: when the collector runs again; it checks in at start and every 3 hours.', False))

    # 2.47.0: the recheck queue (review/index.json rechecks) lists each item with the date it was first queued; one
    # waiting over 24 hours is overdue (the scheduled reviewer runs once a day since 28 Oct 2026). Older indexes have only packets.
    if not queue_readable(review_index, now):
        return problems   # unknown, never cleared: unknown_ids keeps an open overdue alert open
    rechecks = review_index.get('rechecks')
    if isinstance(rechecks, list):
        late = [r for r in rechecks if (hours_since(r.get('first_queued_at'), now) or 0) > LIMITS['queue_overdue_hours']]
        if late:
            problems.append(problem(
                'queue-overdue', 'Rechecks are overdue',
                '%d recheck%s queued for over 24 hours.' % (len(late), '' if len(late) == 1 else 's'),
                ['%s: queued %s (%.0f hours ago). %s' % (r.get('id'), when_text(r.get('first_queued_at')),
                                                         hours_since(r.get('first_queued_at'), now), r.get('reason') or '') for r in late],
                'Next attempt: the scheduled reviewer, which runs once a day (docs/RECHECK-RUNNER.md).', False))
        return problems
    # The queue's current state is its newest packet: older packets stay listed as history, superseded by later ones.
    packets = sorted((p for p in review_index.get('packets') or [] if utc(p.get('generated_at'))),
                     key=lambda p: utc(p['generated_at']))
    overdue = [p for p in packets if utc(p['generated_at']) == utc(packets[-1]['generated_at'])   # two may share the newest time
               and p.get('review_due') and hours_since(p['generated_at'], now) > LIMITS['queue_overdue_hours']]
    if overdue:
        problems.append(problem(
            'queue-overdue', 'Review packets are overdue',
            'The current review packet has been due for over 24 hours.',
            ['%s: prepared %s (%.0f hours ago).' % (p.get('id'), when_text(p.get('generated_at')),
                                                   hours_since(p.get('generated_at'), now)) for p in overdue],
            'Next attempt: the scheduled reviewer, which runs once a day (docs/RECHECK-RUNNER.md).', False))
    return problems


def queue_readable(review_index, now=None):
    """Whether the review index can be judged (audit #239 F11): an object whose rechecks and packets are each absent
    or a list of objects, with at least one of them a list. A wrong-typed rechecks beside a packets list (Muse review of
    PR #241) is unreadable, so packets alone never clear the overdue alert, and a non-object entry never raises.
    Codex verify of PR #241 (VERIFY-4 g): an explicit null rechecks is the producer's "queue unknown"
    (review_queue.cjs), and the list that judges the queue (rechecks, or packets in an older index without rechecks)
    must date every entry, so neither an unknown queue nor an undated entry clears an open alert. An entry dated in
    the future is undated, and an older index's newest packet must say whether its review is due."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(review_index, dict):
        return False
    if 'rechecks' in review_index and review_index['rechecks'] is None:
        return False
    lists = 0
    for key in ('rechecks', 'packets'):
        value = review_index.get(key)
        if value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
            return False
        lists += 1
    if lists == 0:
        return False
    judged, stamp = (review_index['rechecks'], 'first_queued_at') if 'rechecks' in review_index else (review_index['packets'], 'generated_at')
    if not all(past(entry.get(stamp), now) is not None for entry in judged):
        return False
    if stamp == 'first_queued_at' or not judged:
        return True
    newest = max(utc(entry[stamp]) for entry in judged)
    return all(isinstance(entry.get('review_due'), bool) for entry in judged if utc(entry[stamp]) == newest)


def unknown_ids(manifest, review_index, state, now=None):
    """Problems this check could not judge, so their open alerts stay open (audit #239 F11). An unreadable manifest
    leaves every problem unknown, whether or not the saved state remembers it (a lost state closed open issues), and
    so does a manifest with unreadable fields, except the problems check() still raises. An unreadable review index
    (missing, not JSON, or without a rechecks or packets list) leaves the overdue queue unknown. A missing rank has no
    dates or attempt to judge, so the alerts about them stay. Unknown is never "cleared"."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(manifest, dict):
        return (PROBLEMS | set((state or {}).get('open') or {})) - {'site-unreachable'}
    clean, bad = clean_manifest(manifest, now)
    if bad:
        return set(PROBLEMS) - {'site-unreachable'}
    unknown = set() if queue_readable(review_index, now) else {'queue-overdue'}
    if any((clean['cohorts'].get(r) or {}).get('status') != 'available' for r in CONFIG.get('brackets') or []):
        unknown |= {'stats-age', 'pred-age', 'attempt-failed', 'attempt-pred-only'}
    return unknown


def clean_state(raw):
    """The saved state with each field checked (audit #239 F12): valid open problems and dispatch times are kept,
    anything of the wrong shape is dropped and named, so one bad file never stops the watchdog for good."""
    notes = []
    if not isinstance(raw, dict):
        return {}, ['state is not an object'] if raw not in (None, {}) else []
    state = dict(raw)
    opened = state.get('open')
    if opened is not None and not isinstance(opened, dict):
        notes.append('open is not an object'); opened = {}
    good = {k: v for k, v in (opened or {}).items() if isinstance(k, str) and isinstance(v, dict)}
    if opened and len(good) != len(opened):
        notes.append('%d open record(s) were not objects' % (len(opened) - len(good)))
    # An unreadable first_seen would never count as persistent, so its issue would never open (VERIFY-7 g): the record
    # stays open and its clock restarts at this check (next_state).
    undated = [k for k, v in good.items() if v.get('first_seen') is not None and utc(v['first_seen']) is None]
    if undated:
        notes.append('%d open record(s) had an unreadable first_seen' % len(undated))
        good = {k: {f: x for f, x in v.items() if k not in undated or f != 'first_seen'} for k, v in good.items()}
    state['open'] = good
    for key in ('dispatches', 'misses'):
        value = state.get(key)
        if value is not None and not isinstance(value, list):
            notes.append(key + ' is not a list'); value = []
        kept = [v for v in value or [] if (isinstance(v, str) if key == 'dispatches' else isinstance(v, dict))]
        if value and len(kept) != len(value):
            notes.append('%d %s entr%s had the wrong type' % (len(value) - len(kept), key, 'y' if len(value) - len(kept) == 1 else 'ies'))
        state[key] = kept
    return state, notes


def persistent(state, pid, now):
    seen = utc(((state or {}).get('open') or {}).get(pid, {}).get('first_seen'))
    return seen is not None and now - seen >= dt.timedelta(minutes=LIMITS['persist_minutes'])


def refresh_decision(manifest, problems, state, now):
    """Whether to ask publish.yml for a refresh, by the publisher's own rules, and why."""
    fixable = [p for p in problems if p['refresh']]
    if not fixable:
        return {'dispatch': False, 'reason': 'Nothing a GitHub refresh can fix.'}
    if not any(persistent(state, p['id'], now) for p in fixable):
        return {'dispatch': False, 'reason': 'First sighting; the next check confirms it before any refresh.'}
    manifest, bad = clean_manifest(manifest, now)
    if bad:
        return {'dispatch': False, 'reason': 'The live manifest has unreadable fields (' + ', '.join(bad[:5])
                + '), so its pauses, retries and dates are not known; no refresh is requested.'}
    if manifest.get('collection_paused_reason'):
        return {'dispatch': False, 'reason': 'Collection is paused: ' + str(manifest['collection_paused_reason'])}
    if manifest.get('source_pauses'):
        return {'dispatch': False, 'reason': 'A source is paused (' + ', '.join(
            '%s: %s' % kv for kv in manifest['source_pauses'].items()) + '); no refresh is requested until it ends.'}
    retry = manifest.get('required_retry') or {}
    if retry.get('blocked'):
        return {'dispatch': False, 'reason': 'A source blocked the last collection; no automatic refresh is requested.'}
    if int(retry.get('attempts') or 0) >= int(retry.get('limit') or CONFIG.get('required_retry_limit', 2)):
        return {'dispatch': False, 'reason': 'The required-source retry limit (%s) is reached; the next daily collection tries again.'
                % (retry.get('limit') or CONFIG.get('required_retry_limit', 2))}
    if retry.get('pending') and not retry_missed(manifest, now):
        return {'dispatch': False, 'reason': 'A required-source retry is due at ' + when_text((retry_due(manifest) or utc(retry.get('next_at')) or now).isoformat())
                + '; the first hourly run after it is at ' + when_text(first_slot(retry_due(manifest) or now).isoformat()) + '.'}
    scheduled = utc(manifest.get('next_expected_attempt_at'))
    if scheduled and dt.timedelta(0) <= scheduled - now <= dt.timedelta(hours=LIMITS['scheduled_within_hours']):
        return {'dispatch': False, 'reason': 'A scheduled attempt at ' + when_text(manifest['next_expected_attempt_at']) + ' is within the hour.'}
    collector = manifest.get('local_collector') or {}
    checked = utc(collector.get('checked_at'))
    grace = dt.timedelta(hours=CONFIG.get('local_collector_daily_grace_hours', 5))
    if (collector.get('status') == 'connected' and checked
            and dt.timedelta(0) <= now - checked <= dt.timedelta(hours=CONFIG.get('local_collector_recent_hours', 4))
            and now - daily_boundary(now) < grace):
        return {'dispatch': False, 'reason': "Waiting for the Windows collector's daily run until "
                + when_text((daily_boundary(now) + grace).isoformat()) + ', as the publisher does.'}
    sent = sorted(t for t in (past(d, now) for d in (state or {}).get('dispatches') or []) if t)   # a future time would block for good
    if sent and now - sent[-1] < dt.timedelta(hours=LIMITS['cooldown_hours']):
        return {'dispatch': False, 'reason': 'Refresh cooldown: the watchdog asked for one at ' + when_text(sent[-1].isoformat()) + '.'}
    if len([t for t in sent if now - t < dt.timedelta(hours=24)]) >= LIMITS['daily_refreshes']:
        return {'dispatch': False, 'reason': '%d refreshes in the last 24 hours already; the next scheduled attempt follows.'
                % LIMITS['daily_refreshes']}
    return {'dispatch': True, 'reason': 'Refresh requested: ' + ' '.join(p['summary'] for p in fixable)}


def next_state(state, problems, decision, now, unknown=(), notes=()):
    """The watchdog's saved state: open problems, recent refresh requests and the miss log (automation-state).
    A problem in `unknown` keeps its record and is not logged as cleared; `notes` (from clean_state) are logged."""
    state = state or {}
    previous, opened, misses = state.get('open') or {}, {}, list(state.get('misses') or [])
    stamp = now.isoformat()
    if notes:
        misses.append({'id': 'watchdog-state', 'event': 'repaired', 'at': stamp, 'summary': '; '.join(notes)})
    for pid in unknown:
        if pid in previous and pid not in {p['id'] for p in problems}:
            opened[pid] = dict(previous[pid], unknown_since=previous[pid].get('unknown_since') or stamp)
    for p in problems:
        first = (previous.get(p['id']) or {}).get('first_seen')
        # An unreadable or future first_seen would never become persistent; its clock starts now.
        opened[p['id']] = {'first_seen': first if (when := utc(first)) and when <= now else stamp}
        if p['id'] not in previous:
            misses.append({'id': p['id'], 'event': 'started', 'at': stamp, 'summary': p['summary']})
    for pid, record in previous.items():
        if pid not in opened:
            start = utc(record.get('first_seen'))
            misses.append({'id': pid, 'event': 'cleared', 'at': stamp, 'started_at': record.get('first_seen'),
                           'hours': round((now - start).total_seconds() / 3600, 1) if start else None})
    keep = dt.timedelta(days=LIMITS['dispatch_memory_days'])
    dispatches = [d for d in state.get('dispatches') or [] if past(d, now) and now - utc(d) <= keep]
    if decision.get('dispatch'):
        dispatches.append(stamp)
    return {'schema': 1, 'checked_at': stamp, 'open': opened, 'dispatches': dispatches,
            'misses': misses[-LIMITS['miss_log']:]}


def changed(old, new):
    """Whether the saved state differs in anything but its check time (so quiet hours make no commit)."""
    strip = lambda s: {k: v for k, v in (s or {}).items() if k != 'checked_at'}
    return strip(old) != strip(new)


def issue_text(p, decision):
    lines = ['<!-- watchdog:%s -->' % p['id'], '**' + p['summary'] + '**', '']
    lines += ['- ' + d for d in p['details']]
    lines += ['', p['next_attempt']]
    if p['refresh']:
        lines.append('Refresh: ' + decision.get('reason', ''))
    lines += ['', 'Managed by the hourly freshness watchdog (`.github/workflows/watchdog.yml`, `watchdog.py`). '
                  'It updates this issue while the problem lasts and closes it when the problem clears.']
    return 'Watchdog: ' + p['title'], '\n'.join(lines)


def sync_issues(problems, state, decision, api, now, unknown=()):
    """One open issue per persistent problem: created, kept current, closed when cleared. Other issues are untouched.
    An issue whose problem could not be checked this time (`unknown`) stays open as it is."""
    ours = {}
    for issue in api.list_open():
        found = MARKER.search(issue.get('body') or '')
        if found:
            ours.setdefault(found.group(1), issue)
    current = {p['id'] for p in problems}
    for p in problems:
        title, body = issue_text(p, decision)
        if p['id'] in ours:
            issue = ours[p['id']]
            if issue.get('body') != body or issue.get('title') != title:
                api.update(issue['number'], title, body)
        elif persistent(state, p['id'], now):
            api.create(title, body)
    for pid, issue in ours.items():
        if pid not in current and pid not in unknown:
            api.close(issue['number'], 'Cleared at %s: the watchdog no longer sees this problem.' % when_text(now.isoformat()))


class GitHubIssues:
    """The few issue calls the watchdog needs, through the REST API with the workflow's token."""

    def __init__(self, repo, token):
        self.repo, self.token = repo, token

    def call(self, method, path, data=None):
        request = urllib.request.Request('https://api.github.com/repos/' + self.repo + path, method=method,
                                         data=None if data is None else json.dumps(data).encode(),
                                         headers={'Authorization': 'Bearer ' + self.token,
                                                  'Accept': 'application/vnd.github+json',
                                                  'X-GitHub-Api-Version': '2022-11-28',
                                                  'User-Agent': 'predecessor-meta-watchdog'})
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    def ensure_label(self):
        try:
            self.call('POST', '/labels', {'name': LABEL, 'color': 'b60205',
                                          'description': 'Opened and closed by the hourly freshness watchdog'})
        except urllib.error.HTTPError as error:
            if error.code != 422:   # 422: the label already exists
                raise

    def list_open(self):
        rows = self.call('GET', '/issues?state=open&per_page=100&labels=' + LABEL) or []
        return [r for r in rows if 'pull_request' not in r]

    def create(self, title, body):
        return self.call('POST', '/issues', {'title': title, 'body': body, 'labels': [LABEL]})['number']

    def update(self, number, title, body):
        self.call('PATCH', '/issues/%d' % number, {'title': title, 'body': body})

    def close(self, number, comment):
        self.call('POST', '/issues/%d/comments' % number, {'body': comment})
        self.call('PATCH', '/issues/%d' % number, {'state': 'closed', 'state_reason': 'completed'})


def strict_json(raw):
    """Parsed JSON that can be saved again, else ValueError (as predecessor_meta.strict_json, which this standalone
    script does not import): no NaN, no half character pair, no nesting beyond what Python reads."""
    try:
        value = json.loads(raw)
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return value
    except RecursionError:
        raise ValueError('JSON is nested too deeply') from None


def fetch_json(url, attempts=3):
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url + ('&' if '?' in url else '?') + 'watchdog=%d' % time.time(),
                                             headers={'User-Agent': 'predecessor-meta-watchdog', 'Cache-Control': 'no-cache'})
            with urllib.request.urlopen(request, timeout=30) as response:
                return strict_json(response.read())
        # A body cut short raises IncompleteRead, an HTTPException, which is not an OSError.
        except (OSError, ValueError, http.client.HTTPException):
            if attempt + 1 < attempts:
                time.sleep(10)
    return None


def read_file(path):
    """A JSON file, or None when it is missing or unreadable (judged like an unreadable download)."""
    try:
        return strict_json(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--state', type=Path, help='saved watchdog state (automation-state/watchdog.json)')
    parser.add_argument('--out', type=Path, help='where to write the next state')
    parser.add_argument('--manifest', type=Path, help='read this manifest instead of the live one')
    parser.add_argument('--review-index', type=Path, help='read this review index instead of the live one')
    parser.add_argument('--site', default=SITE)
    parser.add_argument('--sync-issues', action='store_true', help='open, update and close GitHub issues')
    args = parser.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    state, notes = {}, []
    if args.state and args.state.exists():
        try:
            state, notes = clean_state(strict_json(args.state.read_text(encoding='utf-8') or '{}'))
        except (OSError, ValueError):
            state, notes = {}, ['state is not JSON']
    for note in notes:
        print('::warning::Watchdog state repaired: ' + note + '. Valid history was kept.')
    manifest = read_file(args.manifest) if args.manifest else fetch_json(args.site + 'manifest.json')
    index = (read_file(args.review_index) if args.review_index
             else fetch_json(args.site + 'review/index.json') if manifest is not None else None)
    release = None if args.manifest else source_release()
    problems = check(manifest, index, now, release=release)
    unknown = unknown_ids(manifest, index, state, now)
    if not (release or {}).get('version'):
        unknown = unknown | {'release-behind'}   # main's release was not read, so the live one was not compared
    if isinstance(manifest, dict) and not queue_readable(index, now):
        print('::warning::The review queue index could not be read; an open overdue-queue alert stays open.')
    decision = refresh_decision(manifest, problems, state, now)
    new = next_state(state, problems, decision, now, unknown, notes)
    if args.sync_issues:
        api = GitHubIssues(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_TOKEN'])
        api.ensure_label()
        sync_issues(problems, new, decision, api, now, unknown)
    if args.out:
        args.out.write_text(json.dumps(new, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    for p in problems:
        print('%s %s %s' % ('PERSISTENT' if persistent(new, p['id'], now) else 'first-seen', p['id'], p['summary']))
    print('refresh: ' + ('requested' if decision['dispatch'] else 'not requested') + ' - ' + decision['reason'])
    if not problems:
        print('All freshness targets met.')
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write('dispatch=%s\nchanged=%s\n' % (str(decision['dispatch']).lower(), str(changed(state, new)).lower()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
