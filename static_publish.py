"""Free static publication, independent of the owner app and its saved data.

Only this module collects. The browser reads immutable, dated public bundles.
--preview-seed renders existing evidence without downloading or changing its dates.
"""
import argparse
import concurrent.futures
import copy
import datetime as dt
import gzip
import zlib
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import predecessor_meta as base
import projection
from shared_server import public_bundle

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / 'free_hosting.json').read_text(encoding='utf8'))
UTC = dt.timezone.utc


def read_json(path, default=None):
    try:
        return base.strict_json(Path(path).read_text(encoding='utf8'))
    except FileNotFoundError:
        return copy.deepcopy(default)


def write_json(path, value):
    # allow_nan=False: a file holding NaN is not JSON to a browser, so it is an error here, never a published file.
    base.atomic_write(Path(path), json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')))


STATE_TIMES = ('last_full_attempt_at', 'patch_transition_at')
# Fields the publisher dereferences as objects. local_collector is read defensively already (VERIFY-8), so a wrong
# local_collector never sets the whole state aside.
STATE_OBJECTS = ('attempts', 'patch_check', 'last_verified_patch_check', 'required_retry', 'pred_retry', 'live_recovery')


NUMBER, COUNT, TIME = object(), object(), object()   # markers for nested_problem


def nested_problem(value, fields):
    """Why a present field of `value` has a type the publisher cannot use, or None. A missing or null field is
    allowed: the publisher reads each one with a default."""
    for key, kind in fields.items():
        item = value.get(key)
        if item is None:
            continue
        if kind is NUMBER:
            ok = isinstance(item, (int, float)) and not isinstance(item, bool)
        elif kind is COUNT:
            ok = isinstance(item, int) and not isinstance(item, bool) and item >= 0
        elif kind is TIME:
            try:
                utc_time(item); ok = True
            except (AttributeError, TypeError, ValueError, OverflowError):
                ok = False
        else:
            ok = isinstance(item, kind)
        if not ok:
            return key + ' has the wrong type'
    return None


def state_problem(state):
    """Why a parsed publication.json cannot be reused, or None (audit #239 F4)."""
    if not isinstance(state, dict):
        return 'state is not an object'
    for key in STATE_OBJECTS:
        # Present means an object: the publisher reads these with state.get(key, {}), which returns an explicit null
        # and then fails (Codex verify of PR #241: "attempts": null skipped the quarantine).
        if key in state and not isinstance(state[key], dict):
            return key + ' is not an object'
    # Muse review of PR #241: a shape-valid but incomplete state such as {} passed, and run() then failed on
    # state['attempts'][bracket] or on int() of a nested count. Every written state carries attempts, and each nested
    # field the publisher reads or converts is checked here, so a wrong one is set aside instead of stopping a run.
    if not isinstance(state.get('attempts'), dict):
        return 'attempts is missing'
    for name, attempt in state['attempts'].items():
        if not isinstance(attempt, dict):
            return 'an attempt is not an object'
        problem = nested_problem(attempt, {'status': str, 'at': str, 'reason': str, 'seconds': NUMBER})
        if problem:
            return 'attempt ' + str(name)[:40] + ' ' + problem
        errors = attempt.get('errors', [])
        if not isinstance(errors, list) or not all(isinstance(e, dict) for e in errors):
            return 'attempt ' + str(name)[:40] + ' errors is not a list of objects'
        # Muse round 2: optional_pred_only and required_source_block match each error's source and detail as text.
        for error in errors:
            problem = nested_problem(error, {'source': str, 'detail': str, 'severity': str})
            if problem:
                return 'attempt ' + str(name)[:40] + ' error ' + problem
    for key, fields in (('required_retry', {'pending': bool, 'blocked': bool, 'attempts': COUNT, 'limit': COUNT, 'next_at': TIME, 'reason': str}),
                        ('pred_retry', {'pending': bool, 'attempts': COUNT, 'limit': COUNT, 'next_at': TIME}),
                        ('patch_check', {'signature': str, 'status': str}),
                        ('last_verified_patch_check', {'signature': str, 'status': str}),
                        ('live_recovery', {'pending': dict, 'since': TIME, 'started': dict, 'checked_at': TIME, 'reason': str})):
        problem = nested_problem(state.get(key) or {}, fields)
        if problem:
            return key + ' ' + problem
    # nested_problem allows a null, but a recovery record without its pending map is not "nothing pending" (Codex verify
    # of PR #241, VERIFY-7 c): it is repaired to '*', so the live manifest is read again.
    if 'live_recovery' in state and not isinstance(state['live_recovery'].get('pending'), dict):
        return 'live_recovery pending has the wrong type'
    # The record is removed once nothing is pending, so an empty map, or a name that is no rank, says only that the
    # list was lost (Muse review of PR #241 at 7089622: held_ranks ignored both, and the site deployed with no hold).
    if 'live_recovery' in state and (not state['live_recovery']['pending']
                                     or any(r != '*' and r not in CONFIG['brackets'] for r in state['live_recovery']['pending'])):
        return 'live_recovery pending names no usable rank'
    # held_ranks and replaced() compare each pending rank's date: one that is not a readable time never compares.
    for rank, at in ((state.get('live_recovery') or {}).get('pending') or {}).items():
        # A date later than now is damaged too: no real bundle would ever be as new, so the hold could not be met.
        if at is not None and past_time(at) is None:
            return 'live_recovery pending ' + str(rank)[:40] + ' is not a readable past time'
    # A start that is no past time would never let the hold end, or end it at once.
    for rank, start in ((state.get('live_recovery') or {}).get('started') or {}).items():
        if start is not None and past_time(start) is None:
            return 'live_recovery started ' + str(rank)[:40] + ' is not a readable past time'
        # Every rank with a start is pending; one that is not says that a pending rank was lost.
        if rank not in state['live_recovery']['pending']:
            return 'live_recovery started ' + str(rank)[:40] + ' names a rank that is not pending'
    for key in STATE_TIMES:
        if state.get(key) is not None:
            try:
                utc_time(state[key])
            except (AttributeError, TypeError, ValueError, OverflowError):
                return key + ' is not a readable time'
    if not savable(state):
        return 'state holds a value that cannot be saved again'
    return None


def savable(value):
    """Whether a value survives being written and read back (base.strict_json): no NaN, no half character pair."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf8')
        return True
    except (TypeError, ValueError, RecursionError):
        return False


def save_state(folder, state):
    """The one way publication.json is written. load_state sets a wrong-shaped state aside, so whatever is written here
    must pass its check: a field that does not (an attempt copied from a damaged live manifest, for example) is left
    out by itself, and the recovery record is repaired, never dropped. Before this, one bad attempt made the next run
    set aside the whole state, and the pending ranks and their hold went with it (Codex verify of PR #241 at 0376232)."""
    dropped = []
    attempts = state.get('attempts')
    state['attempts'] = attempts = attempts if isinstance(attempts, dict) else {}
    for name in [n for n, attempt in attempts.items() if state_problem({'attempts': {n: attempt}})]:
        dropped.append('attempt ' + ascii(name)[:40]); del attempts[name]
    for key in [k for k in state if k not in ('attempts', 'live_recovery') and state_problem({'attempts': {}, k: state[k]})]:
        dropped.append(ascii(key)[:40]); del state[key]
    if 'live_recovery' in state and state_problem({'attempts': {}, 'live_recovery': state['live_recovery']}):
        dropped.append('part of live_recovery')
        state['live_recovery'] = repaired_recovery({'attempts': {}, 'live_recovery': state['live_recovery']})['live_recovery']
    if dropped:
        base.log('Unusable values left out of the saved state: ' + ', '.join(dropped))
    write_json(Path(folder) / 'publication.json', state)


def repaired_recovery(state):
    """The state with a usable live_recovery record, when that record is its only problem, else None. Ranks whose
    entry is readable stay pending with their dates; anything unreadable among them becomes '*' (hold until the
    live manifest is read again). An unreadable start or check time is dropped, so the hold lasts and the next
    restore pass starts the clock (held_ranks)."""
    if not isinstance(state, dict) or 'live_recovery' not in state:
        return None
    rest = {k: v for k, v in state.items() if k != 'live_recovery'}
    if state_problem(rest):
        return None
    record = state['live_recovery'] if isinstance(state['live_recovery'], dict) else {}
    raw = record.get('pending')
    pending, unsure = {}, not isinstance(raw, dict) or not raw
    for rank, at in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(rank, str) and (rank == '*' or rank in CONFIG['brackets']) and (at is None or past_time(at) and savable(at)):
            pending[rank] = at
        else:
            unsure = True
    if isinstance(record.get('started'), dict) and set(record['started']) - set(pending):
        unsure = True
    if unsure:
        pending['*'] = None
    fixed = dict(rest)
    if pending:
        fixed['live_recovery'] = {'pending': pending, 'reason': record['reason'] if isinstance(record.get('reason'), str) and savable(record['reason'])
                                  else 'Live recovery record repaired'}
        for key in ('since', 'checked_at'):
            if past_time(record.get(key)) and savable(record[key]):
                fixed['live_recovery'][key] = record[key]
        # A rank whose own start is unreadable has none: it is held, never given the older `since` instead.
        started = record.get('started')
        if started is not None:
            fixed['live_recovery']['started'] = {r: started[r] if isinstance(started, dict) and past_time(started.get(r)) and savable(started[r])
                                                 else None for r in pending if not isinstance(started, dict) or r in started}
    return fixed if state_problem(fixed) is None else None


def load_state(folder, default=None):
    """The saved publication state, or `default` when there is none. A file that is not JSON or has the wrong shape
    (a truncated cache, audit #239 F4) is moved aside as publication.json.invalid-<time>, never parsed again and never
    saved back into the cache, so the next step (restore_from_live) recovers from the verified live publication."""
    path = Path(folder) / 'publication.json'
    state = None
    try:
        state = json.loads(path.read_text(encoding='utf8'))
        problem = state_problem(state)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, ValueError, RecursionError) as error:
        problem = 'unreadable: ' + str(error)[:200]
    if problem is None:
        dropped = drop_future_times(state)
        if dropped:
            base.log('Saved times later than now ignored: ' + ', '.join(dropped))
        return state
    repaired = repaired_recovery(state)
    if repaired is not None:
        # Codex verify of PR #241 (VERIFY-4 d): an unreadable hold start set the whole state aside, and with it the
        # pending ranks, so the next pass forgot a rank the live site no longer listed. The rest of the state is
        # sound here, so only the recovery record is repaired: its ranks stay pending, and the clock restarts.
        print('::warning::Saved live recovery record repaired (' + problem + '); its ranks stay pending.', flush=True)
        base.log('Live recovery record repaired: ' + problem)
        drop_future_times(repaired)
        write_json(path, repaired)
        return repaired
    # The rest of the state is unusable too, but ranks it names as pending are still missing: only that record goes on.
    kept = repaired_recovery({'schema': 1, 'attempts': {}, 'live_recovery': state['live_recovery']}) if isinstance(state, dict) and 'live_recovery' in state else None
    target = path.with_name('publication.json.invalid-' + base.now_utc().strftime('%Y%m%dT%H%M%SZ'))
    try:
        path.replace(target)
    except OSError:
        path.unlink(missing_ok=True)
    print('::warning::Saved publication state set aside (' + problem + '); recovering from the live publication.', flush=True)
    base.log('Publication state set aside as ' + target.name + ': ' + problem)
    if kept is not None:
        write_json(path, kept)
        return kept
    return copy.deepcopy(default)


def utc_time(value):
    date = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not date.tzinfo:
        raise ValueError('Publication timestamps require a time zone')
    return date.astimezone(UTC)


def past_time(value, now=None):
    """A time something happened as a UTC datetime, or None when it is unreadable or later than now (five minutes of
    clock difference allowed, as base.timestamp_age). A date in 2099 is a damaged value: taken as real it stopped the
    daily collection, refused every later receipt and held publication for good."""
    try:
        when = utc_time(value)
        return when if when - (now or base.now_utc()) <= dt.timedelta(minutes=5) else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def drop_future_times(state):
    """Remove saved times later than now from a usable state, in place, and return their names. A missing time is
    already handled everywhere: the collection is due, the hold clock restarts, a newer receipt is accepted."""
    dropped = []
    records = [(state, 'last_full_attempt_at', ''), (state, 'patch_transition_at', ''),
               (state.get('live_recovery'), 'since', 'live_recovery '), (state.get('local_collector'), 'checked_at', 'local_collector ')]
    started = (state.get('live_recovery') or {}).get('started')
    records += [(started, rank, 'live_recovery started ') for rank in (list(started) if isinstance(started, dict) else ())]
    records += [(attempt, 'at', 'attempt ' + str(name)[:40] + ' ') for name, attempt in state['attempts'].items()]
    for record, key, name in records:
        if not isinstance(record, dict) or record.get(key) is None:
            continue
        try:
            utc_time(record[key])
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue   # unreadable, not future: judged where it is read
        if past_time(record[key]) is None:
            if name.startswith('live_recovery started'):
                record[key] = None   # no start at all: held, never given the older `since` instead
            else:
                del record[key]
            dropped.append(name + key)
    return dropped


def daily_boundary(now):
    hour, minute = map(int, CONFIG['daily_utc'].split(':'))
    boundary = now.astimezone(UTC).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return boundary if now >= boundary else boundary - dt.timedelta(days=1)


def live_signature(official):
    """Fingerprint current/released article content, not future announcements or check time."""
    if official.get('status') != 'verified':
        return None
    live = official.get('live', {})
    if live.get('status') != 'live' or not live.get('version') or not live.get('fingerprint'):
        return None
    # The preceding launch article can contain hotfix sections relevant to this balance patch.
    articles = [a for a in official.get('articles', []) if a.get('status') == 'live']
    rows = sorted((a['version'], a['fingerprint']) for a in articles)
    rows.append(('current', live['version'], live['fingerprint']))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def waits_for_local_collector(state, now):
    """The cloud's daily run waits while the Windows collector is connected and recent (2.37.2).

    The cloud cannot read Pred.gg's public pages, so collecting first only turned the Windows collector's Pred.gg
    sample into a "retained" copy and withheld every tier until the Windows daily collection arrived. The Windows
    collector checks every three hours and runs the same daily boundary, so the cloud gives it a grace period and
    then collects as before. Only GitHub runs wait; the Windows collector itself always collects at the boundary."""
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        return False
    collector = state.get('local_collector') or {}
    try:
        checked = utc_time(collector['checked_at'])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False
    recent = dt.timedelta(hours=CONFIG.get('local_collector_recent_hours', 4))
    grace = dt.timedelta(hours=CONFIG.get('local_collector_daily_grace_hours', 5))
    return (collector.get('status') == 'connected' and dt.timedelta(0) <= now - checked <= recent
            and now - daily_boundary(now) < grace)


def collection_reason(state, official, now, manual=False):
    signature = live_signature(official)
    if manual:
        return 'Manual update'
    last = state.get('last_full_attempt_at')
    if past_time(last, now) is None:   # none, or a damaged one
        return 'Daily update'
    if utc_time(last) < daily_boundary(now) and not waits_for_local_collector(state, now):
        return 'Daily update'
    retry = state.get('required_retry') or {}
    if (retry.get('pending') and not retry.get('blocked')
            and int(retry.get('attempts') or 0) < int(CONFIG.get('required_retry_limit', 2))
            and now-utc_time(last) >= dt.timedelta(hours=CONFIG.get('required_retry_hours', 3))):
        return 'Automatic required-source retry'
    pred = state.get('pred_retry') or {}
    if (COLLECTOR_HOST == 'windows' and pred.get('pending')
            and int(pred.get('attempts') or 0) < int(CONFIG.get('pred_retry_limit', 4))
            and now-utc_time(last) >= dt.timedelta(hours=CONFIG.get('pred_retry_hours', 2.5))):
        return PRED_RETRY
    # Remember attempts as well as successes: an unavailable source is not hammered every check.
    if signature and signature != state.get('last_attempted_signature'):
        return 'Live patch or hotfix article changed'
    if retry and (retry.get('blocked') or int(retry.get('attempts') or 0) >= int(CONFIG.get('required_retry_limit', 2))):
        return None
    transition = state.get('patch_transition_at')
    if (signature and transition and not state.get('blocked_in_last_full')
            and signature != state.get('last_completed_signature')
            and dt.timedelta(0) <= now-utc_time(transition) <= dt.timedelta(hours=CONFIG['patch_window_hours'])
            and now-utc_time(last) >= dt.timedelta(hours=CONFIG['patch_catchup_hours'])):
        return 'Patch-day source catch-up'
    return None


def patch_summary(official):
    live = official.get('live', {})
    return {
        'status': official.get('status', 'failed'),
        'checked_at': official.get('checked_at'),
        'version': live.get('version'), 'url': live.get('url', base.OFFICIAL_INDEX),
        'signature': live_signature(official), 'error': official.get('error'),
        'comparison': official.get('comparison'),
        'announcements': [{k: a.get(k) for k in ('version', 'release_date', 'url', 'title')}
                          for a in official.get('articles', []) if a.get('status') == 'announced'],
    }


def configure_collector(folder):
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    # This directory is dedicated cloud/cache state; never use the installed owner's directory.
    base.DATA_DIR = folder
    base.SNAP_DIR = folder / 'snapshots'
    base.LATEST_BUNDLE = folder / 'latest_bundle.json'
    base.SETTINGS_FILE = folder / 'settings.json'
    base.OUT_HTML = folder / 'unused-export.html'


class RunFetchCache:
    """Deduplicate across cohorts, including failures; stop a blocked host for the entire run."""
    def __init__(self, fetch):
        self.fetch = fetch
        self.lock = threading.Lock()
        self.futures = {}
        self.blocked = set()

    def __call__(self, url, *args, **kwargs):
        host = urlsplit(url).netloc
        with self.lock:
            if host in self.blocked:
                raise base.SourceBlocked('This source was blocked earlier in this publication run: ' + host)
            future = self.futures.get(url)
            owner = future is None
            if owner:
                future = self.futures[url] = concurrent.futures.Future()
        if not owner:
            return future.result()
        try:
            result = self.fetch(url, *args, **kwargs)
            future.set_result(result)
            return result
        except Exception as error:
            if isinstance(error, base.SourceBlocked):
                with self.lock:
                    self.blocked.add(host)
            future.set_exception(error)
            raise


COLLECTOR_HOST = None   # the Windows updater sets this to 'windows'; GitHub Actions is detected; anything else is 'local'
COLLECTOR_HOSTS = ('cloud', 'windows', 'local')
CORE_SOURCES = ('statz_tierlist', 'statz_hero_pages', 'omeda_heroes', 'omeda_items')
DATED_SOURCES = CORE_SOURCES + ('pred_scoped', 'pred_game_data')


def collector_identity():
    """Who actually ran this collection. Recorded on the bundle so the manifest reports facts, not configuration."""
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        return {'host': 'cloud', 'run_id': os.environ.get('GITHUB_RUN_ID'), 'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'),
                'tool_version': base.VERSION}
    # Outside GitHub Actions a collection is never labelled cloud, whatever a caller sets.
    return {'host': 'windows' if COLLECTOR_HOST == 'windows' else 'local', 'run_id': None, 'run_attempt': None,
            'tool_version': base.VERSION}


def validate_collector(bundle):
    """Provenance arrives with imported data, so it is checked like data: a known host and short plain values."""
    collector = bundle.get('collector')
    if collector is None:
        return   # collected before provenance was recorded; the manifest says so
    if not isinstance(collector, dict) or collector.get('host') not in COLLECTOR_HOSTS or set(collector) - {'host', 'run_id', 'run_attempt', 'tool_version', 'retained_from'}:
        raise ValueError('Bundle carries an invalid collector record')
    if 'retained_from' in collector:
        origin = collector['retained_from']
        if not isinstance(origin, dict) or not origin or set(origin) - {'statz', 'pred', 'omeda'} or any(v not in COLLECTOR_HOSTS + ('unrecorded',) for v in origin.values()):
            raise ValueError('Bundle carries an invalid collector retained_from')
    for key in ('run_id', 'run_attempt', 'tool_version'):
        value = collector.get(key)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r'[0-9A-Za-z._-]{1,40}', value)):
            raise ValueError('Bundle carries an invalid collector ' + key)


def older_sources(previous, incoming):
    """Dated sources (Statz, Omeda and Pred.gg) whose fetch date in an incoming bundle is older than, or missing
    compared with, what is already published.

    A newer assembly date never makes an older source fresh, so such a bundle must not replace the publication."""
    older = []
    for key in DATED_SOURCES:
        before = (previous.get('sources') or {}).get(key) or {}
        after = (incoming.get('sources') or {}).get(key) or {}
        status = str(before.get('status') or '')
        if not (status in ('ok', 'retained', 'discontinued') or status.startswith('partial')):
            # A published source that holds no data (failed, unavailable) has no date to protect. Nor does a Pred.gg
            # page-table sample whose rank filter is unconfirmed (16 Dec 2026): it is never retained, so protecting
            # its date would refuse every later collection whose Pred.gg read failed, fresh Statz included.
            continue
        try:
            if before.get('fetched_at') and (not after.get('fetched_at') or utc_time(after['fetched_at']) < utc_time(before['fetched_at'])):
                older.append(key)
        except (TypeError, ValueError):
            older.append(key)
    return older


def validate_public_bundle(bundle, bracket):
    validate_collector(bundle)
    if bracket not in base.BRACKETS or bundle.get('bracket', {}).get('segment') != bracket:
        raise ValueError('Published bundle has the wrong rank bracket')
    if not isinstance(bundle.get('heroes'), dict) or not bundle['heroes'] or not isinstance(bundle.get('tier_list'), list) or (not bundle['tier_list'] and not base.bundle_statz_discontinued(bundle)):
        raise ValueError('Published bundle is missing heroes or tier rows')
    utc_time(bundle['generated_at'])
    good, reason = base.bundle_is_complete(bundle)
    if not good:
        raise ValueError('Bundle is not a complete successful collection: ' + reason)
    # Clean statuses are not enough: the same row validation guards every publication path.
    try:
        base.validate_bundle_rows(bundle)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError('Bundle failed validation: unexpected structure (%r)' % (error,))
    except ValueError as error:
        raise ValueError('Bundle failed validation: ' + str(error))
    return public_bundle(bundle)


def retain_success(bundle, folder):
    bracket = bundle.get('bracket', {}).get('segment')
    clean = validate_public_bundle(bundle, bracket)
    raw = json.dumps(clean, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf8')
    target = Path(folder) / 'bundles' / (bracket + '.json.gz')
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.tmp')
    temp.write_bytes(gzip.compress(raw, mtime=0))
    os.replace(temp, target)
    return clean


# Everything reading a stored file can raise when the file is truncated, corrupted, or not a JSON object.
STORED_BUNDLE_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, zlib.error)


def load_success(folder, bracket):
    target = Path(folder) / 'bundles' / (bracket + '.json.gz')
    if not target.exists():
        return None
    return validate_public_bundle(base.strict_json(gzip.decompress(target.read_bytes())), bracket)


def validate_publication_bundle(bundle, bracket):
    if base.bundle_is_complete(bundle)[0]:
        return validate_public_bundle(bundle, bracket)
    validate_collector(bundle)
    if bracket not in base.BRACKETS or bundle.get('bracket', {}).get('segment') != bracket:
        raise ValueError('Published bundle has the wrong rank bracket')
    utc_time(bundle['generated_at'])
    if not base.bundle_is_publishable(bundle):
        raise ValueError('Partial collection has no validated independent source update')
    if not bundle.get('heroes') or not isinstance(bundle.get('tier_list'), list):
        raise ValueError('Partial collection is missing its roster or tier structure')
    if not any(e.get('severity') == 'error' for e in bundle.get('errors', [])):
        raise ValueError('Partial collection must name its unavailable source')
    clean = stamp_page_coverage(public_bundle(bundle), bundle)
    coverage = clean['sources'].get('statz_hero_pages', {}).get('coverage') or {}
    clean['refresh_result'] = ('partial: %d of %d Statz hero pages failed; those roles are unavailable and nothing was filled in; inspect each source date'
                               % (coverage['failed'], coverage['requested']) if coverage.get('usable') and coverage.get('failed')
                               else 'partial: independent sources updated; inspect each source date')
    return clean


def stamp_page_coverage(clean, bundle):
    """Publish the publisher's own verdict on hero-page coverage, never the collector's claim.

    The apps use Statz roles from a collection with failed pages only when this says usable, which
    requires the counts to reconcile within the failure share AND the whole update to validate."""
    pages = (clean.get('sources') or {}).get('statz_hero_pages')
    if not isinstance(pages, dict):
        return clean
    coverage = base.hero_page_coverage(pages.get('requested'), pages.get('ok'), pages.get('failed'), pages.get('conflicting'))
    if not coverage['failed'] and not coverage['conflicting'] and 'coverage' not in pages:
        return clean   # nothing is missing: the source record is published exactly as collected
    coverage['usable'] = bool(coverage['usable'] and base.bundle_has_fresh_statz(bundle))
    clean['sources'] = dict(clean['sources'], statz_hero_pages=dict(pages, coverage=coverage))
    return clean


def retain_publication(bundle, folder):
    if base.bundle_is_complete(bundle)[0]:
        return retain_success(bundle, folder)
    bracket = bundle.get('bracket', {}).get('segment')
    clean = validate_publication_bundle(bundle, bracket)
    target = Path(folder) / 'partial-bundles' / (bracket + '.json.gz')
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.tmp')
    raw = json.dumps(clean, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf8')
    temp.write_bytes(gzip.compress(raw, mtime=0))
    os.replace(temp, target)
    return clean


def bundle_digest(bundle):
    """The sha256 of a bundle's content, independent of key order and compression (PRED-M8)."""
    return hashlib.sha256(json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf8')).hexdigest()


def stored_form(bundle):
    """The bundle exactly as load_publication returns it once retain_publication has stored it, without storing it."""
    bracket = bundle.get('bracket', {}).get('segment')
    validate = validate_public_bundle if base.bundle_is_complete(bundle)[0] else validate_publication_bundle
    clean = validate(bundle, bracket)
    return validate(json.loads(json.dumps(clean, ensure_ascii=False, separators=(',', ':'))), bracket)


def import_record_path(folder, bracket):
    return Path(folder) / 'import-records' / (str(bracket) + '.json')


def read_import_record(folder, bracket):
    """The local importer's record of the bundle it stored for a bracket, or None when absent or unreadable."""
    try:
        record = read_json(import_record_path(folder, bracket))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and isinstance(record.get('contents'), list) else None


def write_import_record(folder, bracket, record):
    path = import_record_path(folder, bracket)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, record)


def store_review_replay(folder, bracket, before, reviewed):
    """Store a review replay of a published bundle and return what publication now holds (#228, VERIFY-8, VERIFY-9).

    When the local importer's record names the replayed bundle's content, the record first names the replay's content
    too, and only then is the replay stored, so the receipt still finds its own bundle published whichever copy is
    stored. If that record cannot be written, the replay is published this run without being stored and is made again
    at the next publication, so the record never falls behind the stored copy. After the replay is stored, the record
    keeps only the stored content; a failure there leaves both contents, which still name only this collection."""
    record = read_import_record(folder, bracket)
    if record and bundle_digest(before) in record['contents'] and reviewed.get('generated_at') == before.get('generated_at') \
            and reviewed.get('collector') == before.get('collector'):
        replay = bundle_digest(stored_form(reviewed))
        try:
            write_import_record(folder, bracket, dict(record, contents=[bundle_digest(before), replay]))
        except OSError as error:
            base.log('Review replay not stored for ' + str(bracket) + ' (import record not written): ' + str(error)[:200])
            return stored_form(reviewed)
        stored = retain_publication(reviewed, folder)
        try:
            loaded = load_publication(folder, bracket)
            if loaded is not None and bundle_digest(loaded) == replay:
                write_import_record(folder, bracket, dict(record, contents=[replay]))
        except OSError as error:
            base.log('Import record kept both copies for ' + str(bracket) + ': ' + str(error)[:200])
        return stored
    return retain_publication(reviewed, folder)


def load_publication(folder, bracket):
    try:
        complete = load_success(folder, bracket)
    except STORED_BUNDLE_ERRORS as error:
        # A stored bundle that no longer validates is never published and never crashes the run.
        complete = None
        base.log('Stored complete bundle rejected for ' + bracket + ': ' + str(error))
    target = Path(folder) / 'partial-bundles' / (bracket + '.json.gz')
    partial = None
    if target.exists():
        try:
            partial = validate_publication_bundle(base.strict_json(gzip.decompress(target.read_bytes())), bracket)
        except STORED_BUNDLE_ERRORS as error:
            base.log('Independent update unavailable for ' + bracket + ': ' + str(error))
    candidates = [b for b in (complete, partial) if b]
    return max(candidates, key=lambda b: utc_time(b['generated_at'])) if candidates else None


def import_public_seed(path, folder):
    """Import a validated public snapshot without changing its date or replacing newer data."""
    seed = base.strict_json(gzip.decompress(Path(path).read_bytes()))
    bracket = seed.get('bracket', {}).get('segment')
    seed = validate_public_bundle(seed, bracket)
    try:
        previous = load_success(folder, bracket)
    except STORED_BUNDLE_ERRORS as error:
        # A stored bundle that fails validation is unusable: treat it as absent so the validated, dated seed
        # replaces it, instead of stopping every scheduled run before anything is published.
        base.log('Stored complete bundle rejected for ' + str(bracket) + ': ' + str(error))
        previous = None
        # The run keeps a verified copy of the last publication beside its collector. When that copy is newer than
        # the seed, restore it (dates unchanged) instead of moving the published date back to the seed's.
        backup = Path(folder) / 'collector' / ('last_successful_' + str(bracket) + '.json')
        try:
            if backup.exists():
                copy_ = validate_public_bundle(base.load_bundle(backup), bracket)
                if utc_time(copy_['generated_at']) > utc_time(seed['generated_at']):
                    retain_success(copy_, folder)
                    base.log('Restored ' + str(bracket) + ' from the verified collector copy dated ' + copy_['generated_at'] + '.')
                    return False
        except STORED_BUNDLE_ERRORS as problem:
            base.log('Collector copy unusable for ' + str(bracket) + ': ' + str(problem))
    if previous and utc_time(previous['generated_at']) >= utc_time(seed['generated_at']):
        return False
    retain_success(seed, folder)
    return True


LIVE_SITE = 'https://gn45db4tjc-ship-it.github.io/predecessor-meta/'


def _live_get(url, attempts=3):
    """The exact published bytes (base.http_get decodes text, which would break the sha256 check)."""
    import urllib.error
    import urllib.request
    last = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': base.USER_AGENT, 'Cache-Control': 'no-cache'})
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            last = error
            if error.code < 500:
                raise
        except Exception as error:
            last = error
        if attempt + 1 < attempts:
            time.sleep(2)
    raise last


def restore_from_live(folder, site_url=LIVE_SITE, fetch=None):
    """Restore a lost Actions cache from the live publication before anything older (2.43.0).

    Runs when the state is missing or was set aside as invalid (load_state), and again while an earlier restore left
    ranks pending (`live_recovery`). Each bundle must match the live manifest's sha256 and date; it is stored exactly
    as published, so no source date, status or sample changes. The schedule state is taken from the live manifest, so
    the run continues as if the cache had survived (no surprise full collection). A rank the live site had available
    that cannot be restored stays pending in `live_recovery` (audit #239 F5): render_site holds deployment while a
    pending rank has no validated bundle, so a partial restore never replaces the working site with fewer ranks, and
    the next run tries that rank again. Anything unreachable keeps the whole restore pending."""
    folder = Path(folder)
    report = {'restored': [], 'rejected': {}, 'error': None}
    state = load_state(folder)
    recovery = (state or {}).get('live_recovery') or {}
    if state is not None and not recovery.get('pending'):
        return report
    fetch = fetch or _live_get
    now = base.iso(base.now_utc())

    # The ranks known to be missing, as {rank: (date needed, start of its hold)}. A date that was lost is None.
    known = {b: (at if past_time(at) else None, base.iso(hold_start(recovery, b)) if hold_start(recovery, b) else None) for b, at in (recovery.get('pending') or {}).items()}

    def pending_record(ranks, why):
        # A rank's first failure starts its hold clock; a later one keeps it, and never lends it to another rank.
        started = {b: known.get(b, (None, None))[1] or now for b in ranks}
        return {'pending': ranks, 'since': min(started.values(), key=utc_time), 'started': started, 'checked_at': now, 'reason': why}

    def pending(ranks, why):
        current = load_state(folder) or {'schema': 1, 'attempts': {}}
        current['live_recovery'] = pending_record(ranks, why)
        save_state(folder, current)

    try:
        manifest = base.strict_json(fetch(site_url + 'manifest.json'))
        cohorts = manifest['cohorts']
        if not isinstance(cohorts, dict):
            raise ValueError('cohorts missing')
    except Exception as error:
        report['error'] = 'Live manifest unavailable: ' + str(error)[:200]
        base.log('Cache restore from the live site skipped. ' + report['error'])
        # '*' says that which ranks the live site had is unknown. A record in which each rank has its own start names every
        # missing rank or holds '*', so one unreadable pass adds nothing to it (Issue #284: it hid the ranks' names, and
        # began another hold). One saved before that may lack a rank that only the published record names, so it gets '*',
        # held from the record's own start: a gap nobody can see now is not published over, and one whose hold is over is
        # not held again (Codex's prechecks of PR #298). The record is saved all the same: a rank without a start gets
        # one here, or its hold would last as long as the site is away.
        if 'started' not in recovery and '*' not in known:
            start = hold_start(recovery, '*')
            known['*'] = (None, base.iso(start) if start else None)
        pending({b: at for b, (at, _) in known.items()}, report['error'])
        return report
    wanted = [b for b in CONFIG['brackets'] if isinstance(cohorts.get(b), dict) and cohorts[b].get('status') == 'available']
    # render_site gives every rank it lists a status and never publishes without an available one. A listed rank that is
    # not an object with a known status, an available rank without a usable date, or no available rank at all means the
    # manifest is damaged, not that the site has fewer ranks: which ranks it had is unknown, so '*' stays pending and
    # the deployment is held, while the ranks it does describe are still restored.
    damaged = [b for b in CONFIG['brackets'] if b in cohorts and not (isinstance(cohorts[b], dict) and (
        cohorts[b].get('status') == 'unavailable'
        or cohorts[b].get('status') == 'available' and past_time(cohorts[b].get('generated_at'))))]
    unsure = ('the live manifest has no usable entry for ' + ', '.join(damaged) if damaged
              else None if wanted else 'the live manifest lists no available rank')
    listed = [b for b in wanted if b not in damaged]
    if state is not None:
        wanted = [b for b in wanted if not replaced(load_publication(folder, b), cohorts[b].get('generated_at'))]
    restored = {}
    for bracket in wanted:
        entry = cohorts.get(bracket) or {}
        try:
            if not entry.get('url') or not entry.get('sha256'):
                raise ValueError('the live manifest names no bundle and sha256')
            raw = fetch(site_url + entry['url'])
            if hashlib.sha256(raw).hexdigest() != entry['sha256']:
                raise ValueError('sha256 differs from the live manifest')
            bundle = base.strict_json(raw)
            if bundle.get('generated_at') != entry.get('generated_at'):
                raise ValueError('generated_at differs from the live manifest')
            if past_time(bundle['generated_at']) is None:
                raise ValueError('generated_at is later than now')
            retain_publication(bundle, folder)
            restored[bracket] = entry
        except Exception as error:
            report['rejected'][bracket] = str(error)[:200]
            base.log('Cache restore rejected the live ' + bracket + ' bundle: ' + report['rejected'][bracket])
    report['restored'] = sorted(restored)
    left = {b: cohorts[b].get('generated_at') for b in sorted(report['rejected']) if b not in damaged}
    if unsure:
        left['*'] = None
        report['rejected']['*'] = unsure
        base.log('Cache restore from the live site is incomplete: ' + unsure + '.')
    # Our own publication can lack ranks: once a hold ends the site goes out without them and names them. Whatever it names
    # stays pending, whether or not a state survived to say so (Issue #284: a second cache loss forgot them).
    published = published_recovery(manifest)
    for b, (at, start) in published.items():
        mine = known.get(b)
        if mine is None:
            known[b] = (at, start)
        else:
            known[b] = (max(filter(None, (at, mine[0])), key=utc_time, default=None), min(filter(None, (start, mine[1])), key=utc_time, default=None))
    for b, (at, start) in known.items():
        if at is None and b != '*':
            # Its own date was lost. A live site that lists the rank and names nothing missing says it. Otherwise it stays
            # unknown, never a guess that would outlast the rank's return: until then only a bundle as new as the hold
            # replaces the rank, or one collected from now on (needed; Codex's checks of PR #298).
            known[b] = (cohorts[b]['generated_at'] if not published and b in listed else None, start)
    if '*' in known and '*' not in left:
        # Only a manifest from before the unknown period says which ranks there were; one published after the hold ended
        # is our own, made without that knowledge. Otherwise '*' ends once every rank is collected again (unreplaced).
        start, at = known['*'][1], past_time(manifest.get('published_at'))
        if '*' in published or not at or start and at >= utc_time(start):
            if unreplaced(folder, {'pending': {'*': None}, 'started': {'*': start}}):
                left['*'] = None
                report['rejected'].setdefault('*', 'the live manifest was published without knowing every rank')
    # A rank published as unavailable after the hold expired is no longer available on the live site, so it is
    # not in `wanted`; it stays pending, with its original date, until a validated bundle replaces it (Codex
    # review of #241 at 7c5dc11: the record, and with it the watchdog alert, vanished on the next pass).
    # Codex verify of PR #241 (VERIFY-4 d): a rank the live site now serves only in an older bundle was restored
    # from it and dropped from the record, so the hold for the missing newer bundle ended. A pending rank stays
    # pending until a bundle at least as new as the one the live site had replaces it.
    for b, (at, start) in known.items():
        if b == '*' or b not in CONFIG['brackets']:
            continue
        # A rank whose older live bundle also failed keeps the newer date it was pending for (Codex review of #241
        # at 29927c9: the older date replaced it, and restoring that older bundle next time ended the hold).
        if b in left:
            if not at:
                left[b] = None
            elif not replaced({'generated_at': left[b]} if left[b] else None, at):
                left[b] = at
        elif not replaced(load_publication(folder, b), needed({'pending': {b: at}, 'started': {b: start}}, b)):
            left[b] = at
            report['rejected'].setdefault(b, 'not on the live site any more and not replaced' if b not in wanted
                                          else 'the live site now serves an older bundle than the one pending')
    why = 'Live bundles could not be restored: ' + '; '.join(k + ': ' + v for k, v in report['rejected'].items())[:300]
    if state is not None:
        # A later pass over pending ranks: only the recovery record and the restored attempts change.
        state = load_state(folder) or state
        described = restored
        if recovery_only(state):
            # Only the recovery record outlived a damaged state (load_state): its schedule is lost as well, while the
            # stored bundles may all be sound. Take both from the live manifest, as a first restore does.
            described = {b: cohorts[b] for b in CONFIG['brackets'] if isinstance(cohorts.get(b), dict)
                     and cohorts[b].get('status') == 'available' and load_publication(folder, b)}
            take_schedule(state, manifest, described)
        for k, e in described.items():
            if isinstance(e.get('last_attempt'), dict):
                state.setdefault('attempts', {})[k] = copy.deepcopy(e['last_attempt'])
        if left:
            state['live_recovery'] = pending_record(left, why)
        else:
            state.pop('live_recovery', None)
        save_state(folder, state)
        if restored:
            base.log('Restored pending ' + ', '.join(report['restored']) + ' from the live publication (dates unchanged).')
        return report
    if not restored:
        if left:
            pending(left, why)
        return report
    state = {'schema': 1, 'attempts': {k: copy.deepcopy(e['last_attempt']) for k, e in restored.items() if isinstance(e.get('last_attempt'), dict)}}
    take_schedule(state, manifest, restored)
    if os.environ.get('COLLECTION_RELEASE'):
        state['collection_release'] = os.environ['COLLECTION_RELEASE']
    state['restored_from_live'] = {'at': now, 'site': site_url, 'published_at': manifest.get('published_at'),
                                   'brackets': sorted(restored)}
    if left:
        state['live_recovery'] = pending_record(left, why)
    # A live manifest field of the wrong shape is left out by itself; the bundles and the other fields are kept.
    save_state(folder, state)
    base.log('Restored ' + ', '.join(report['restored']) + ' from the live publication of ' + str(manifest.get('published_at')) + ' (dates unchanged).')
    return report


def recovery_only(state):
    """Whether a damaged or lost state left nothing but its recovery record (load_state, pending)."""
    return set(state) <= {'schema', 'attempts', 'live_recovery'} and not state.get('attempts')


def take_schedule(state, manifest, entries):
    """The schedule a lost state held, taken from the live manifest, so the run goes on as if the cache had survived."""
    for key in ('last_full_attempt_at', 'patch_check', 'last_verified_patch_check', 'local_collector', 'required_retry'):
        if manifest.get(key) is not None:
            state[key] = copy.deepcopy(manifest[key])
    # A signature that is not text is unknown: the next check compares nothing and the article counts as new.
    signatures = [e.get('source_signature') for e in entries.values()]
    if signatures and isinstance(signatures[0], str) and all(s == signatures[0] for s in signatures):
        state['last_attempted_signature'] = state['last_completed_signature'] = signatures[0]


def replaced(bundle, live_generated_at):
    """True when a stored bundle can stand in for a live one: it exists and is no older than the live copy, so an old
    committed seed never counts as the replacement of a newer live rank."""
    if not bundle:
        return False
    if not live_generated_at:
        return True
    try:
        return utc_time(bundle['generated_at']) >= utc_time(live_generated_at)
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return False


def unreplaced(folder, recovery, now=None):
    """The pending ranks no stored bundle replaces. '*' (the live manifest could not be read, so which ranks it had is
    unknown) counts as replaced once every rank has a bundle collected since its hold began: that set is complete and
    newer than anything the live site had then (Muse review of PR #241 at 3c4d452)."""
    left = []
    for rank, at in sorted(recovery['pending'].items()):
        if rank == '*':
            start = hold_start(recovery, rank, now)
            if start is None or not all(replaced(load_publication(folder, r), base.iso(start)) for r in CONFIG['brackets']):
                left.append(rank)
        elif rank in CONFIG['brackets'] and not replaced(load_publication(folder, rank), needed(recovery, rank, now)):
            left.append(rank)
    return left


def needed(recovery, rank, now=None):
    """The date a bundle must have to replace a pending rank; None only for '*'. A rank whose own date was lost needs one
    as new as its hold, because the bundle it lost was collected before that; without a start either, nothing stored yet
    replaces it (Codex's check of PR #298: with no date, any older bundle did)."""
    if rank == '*':
        return None
    at = recovery['pending'].get(rank)
    return at if past_time(at, now) else base.iso(hold_start(recovery, rank, now) or now or base.now_utc())


def hold_start(recovery, rank, now=None):
    """When a pending rank's own hold began, or None when no readable time says so. Each rank has its own clock
    (`started`), so a rank that fails later gets its full hold and one whose hold ended is not held again. Only a
    record from before ranks had their own starts uses `since` (Issue #284). In any other, `since` is the earliest start
    of all, so a rank whose own is missing has none: with `since` its hold ended too early (Codex's check of PR #298)."""
    if 'started' not in recovery:
        return past_time(recovery.get('since'), now)
    return past_time(recovery['started'].get(rank), now) if isinstance(recovery['started'], dict) else None


def split_pending(folder, state, now):
    """The unreplaced pending ranks as (still held, hold ended)."""
    recovery = (state or {}).get('live_recovery') or {}
    if not isinstance(recovery.get('pending'), dict) or not recovery['pending']:
        return [], []
    now = now or base.now_utc()
    limit = dt.timedelta(hours=CONFIG.get('live_recovery_hold_hours', 24))
    held, ended = [], []
    for rank in unreplaced(folder, recovery, now):
        # A pending rank with no readable start time stays held (Muse review of PR #241: a missing `since` lifted the
        # hold at once). restore_from_live gives it a start time on its next pass, so the window still ends.
        start = hold_start(recovery, rank, now)
        (held if start is None or now - start <= limit else ended).append(rank)
    return held, ended


def held_ranks(folder, state, now=None):
    """Ranks the live site had available that this state has no validated bundle for (none, or only an older one),
    while the recovery hold lasts (`live_recovery_hold_hours`, 24 by default). '*' means the live manifest itself
    could not be read. After the hold, publication goes ahead so a site that is really gone can still be rebuilt;
    the pending record stays in the state, so the gap remains visible."""
    return split_pending(folder, state, now)[0]


def expired_hold(folder, state, now=None):
    """Ranks still pending and unreplaced after the recovery hold ended (Will's decision of 28 Nov 2026 on PR #241:
    keep the 24-hour limit, and alert). Publication goes ahead; the manifest names these ranks so the watchdog opens
    an issue. Empty while the hold lasts, when nothing is pending, or when every pending rank was replaced.

    The record is whole: each rank with the date it needs (null when unknown) and its own start. The saved state can be lost again, and this
    publication is then all that says which ranks are missing (Issue #284)."""
    ranks = split_pending(folder, state, now)[1]
    if not ranks:
        return {}
    recovery = state['live_recovery']
    started = {r: base.iso(hold_start(recovery, r, now)) for r in ranks}
    return {'ranks': ranks, 'since': min(started.values(), key=utc_time), 'hold_hours': CONFIG.get('live_recovery_hold_hours', 24),
            'reason': recovery.get('reason'), 'pending': {r: recovery['pending'].get(r) for r in ranks}, 'started': started}


def published_recovery(manifest):
    """The missing ranks a published manifest names itself (expired_hold), as {rank: (date needed, start)}. Every rank that
    any part of the record names counts. A part that names something unusable, or no rank at all, says that a rank is
    missing without saying which: '*', with no start, so the hold begins again. A rank whose own date or start is lost
    never takes another rank's: it is None here, and restore_from_live decides what replaces that rank."""
    if 'recovery_expired' not in manifest:
        return {}
    record = manifest['recovery_expired'] if isinstance(manifest['recovery_expired'], dict) else {}
    named = record.get('ranks') if isinstance(record.get('ranks'), list) else [None]
    for key in ('pending', 'started'):
        if key in record:
            named = named + (list(record[key]) if isinstance(record[key], dict) else [])
    ranks = {r for r in named if isinstance(r, str) and (r == '*' or r in CONFIG['brackets'])}
    dates = record['pending'] if isinstance(record.get('pending'), dict) else {}
    known = {}
    for rank in sorted(ranks):
        start = hold_start(record, rank)
        known[rank] = (dates[rank] if rank != '*' and past_time(dates.get(rank)) else None, base.iso(start) if start else None)
    if not ranks or any(not isinstance(r, str) or r not in ranks for r in named):
        known['*'] = (None, None)
    return known


def output_flag(name, value):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf8') as stream:
            stream.write(name + '=' + str(value).lower() + '\n')


def publication_report(state):
    """Small public diagnostic: source failures remain inspectable without a website."""
    report = {key: state.get(key) for key in ('last_full_attempt_at', 'last_full_seconds')}
    report['patch_check'] = {key: state.get('patch_check', {}).get(key)
                             for key in ('status', 'checked_at', 'version', 'error')}
    report['cohorts'] = {}
    for bracket in CONFIG['brackets']:
        attempt = state.get('attempts', {}).get(bracket, {})
        report['cohorts'][bracket] = {
            key: attempt.get(key) for key in ('status', 'at', 'seconds')}
        report['cohorts'][bracket]['errors'] = [
            {key: error.get(key) for key in ('source', 'severity', 'detail')}
            for error in attempt.get('errors', [])]
    return report


def diagnose_pred(folder):
    """Explicit maintenance probe: one public page, no statistical collection."""
    folder = Path(folder)
    state = load_state(folder, {})
    if state.get('blocked_in_last_full'):
        result = {'status': 'withheld', 'reason': 'Previous source block; no new request sent'}
    else:
        try:
            raw, http_status, seconds = base.http_get(base.PRED_BASE + '/heroes')
            scripts = re.findall(r'<script([^>]*)>', raw, re.I)
            # Report visible text and asset paths, never inline script values or challenge tokens.
            visible = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', raw, flags=re.S | re.I)
            asset_paths = [urlsplit(src).path for attrs in scripts
                           for src in re.findall(r'\bsrc=["\']([^"\']+)["\']', attrs)]
            result = {'seconds': seconds, 'characters': len(raw),
                      'title': [base.clean_text(v)[:160] for v in re.findall(r'<title>(.*?)</title>', raw, re.S | re.I)],
                      'script_count': len(scripts), 'embedded_marker_count': raw.count('data-sveltekit-fetched'),
                      'http_status': http_status,
                      'headings': [base.clean_text(v)[:240] for v in re.findall(r'<h1\b[^>]*>(.*?)</h1>', visible, re.S | re.I)],
                      'noscript': [base.clean_text(v)[:240] for v in re.findall(r'<noscript\b[^>]*>(.*?)</noscript>', visible, re.S | re.I)],
                      'script_paths': asset_paths,
                      'sveltekit_markers': raw.count('sveltekit'),
                      'access_notice_markers': [v for v in ('challenge-platform', 'just a moment', 'access denied',
                                                          'verify you are human', 'enable javascript and cookies') if v in raw.lower()]}
            try:
                result.update(status='ok', payload_count=len(base.pred_payloads(raw)))
            except ValueError as error:
                result.update(status='failed', error=str(error))
        except Exception as error:
            result = {'status': 'failed', 'error': str(error)}
    result['checked_at'] = base.iso(base.now_utc())
    write_json(folder / 'pred-diagnostic.json', result)
    base.log('Pred.gg diagnostic: ' + json.dumps(result, ensure_ascii=False))
    return result


def optional_pred_only(attempt, bundle):
    """Nonfatal missing optional source, never a claim of complete/fresh Pred data."""
    errors = attempt.get('errors', [])
    return bool(CONFIG.get('pred_optional') and attempt.get('status') == 'partial'
                and bundle and (base.bundle_has_fresh_statz(bundle) or base.bundle_has_discontinued_statz_update(bundle)) and errors
                and all(re.fullmatch(r'Pred\.gg(?: .*|)', str(e.get('source') or '')) for e in errors))


def attempt_satisfied(attempt, bundle):
    return attempt.get('status') == 'ok' or optional_pred_only(attempt, bundle)


def required_source_block(attempt):
    return any(re.search(r'403|429|blocked|rate.limit', str(e.get('detail') or ''), re.I)
               and not (CONFIG.get('pred_optional') and re.fullmatch(r'Pred\.gg(?: .*|)', str(e.get('source') or '')))
               for e in attempt.get('errors', []))


PRED_RETRY = 'Pred.gg retry'
# What never is retried, and what another collection can fix: a dropped or timed-out connection or a server error.
# Defined once in predecessor_meta, whose page-table errors publish fixed wordings chosen to match them (PR #261).
PRED_STOP = base.PRED_STOP
PRED_TRANSIENT = base.PRED_TRANSIENT


def pred_retryable(attempt):
    """A Pred.gg error worth another collection the same day (2.53.3): a dropped connection or a server error, never an
    access answer, a pause or a stop (Pred.gg's access stops are never retried around)."""
    errors = [e for e in attempt.get('errors', []) if e.get('severity') == 'error'
              and re.fullmatch(r'Pred\.gg(?: .*|)', str(e.get('source') or '')) and e.get('source') != 'Pred.gg retained data']
    details = [str(e.get('detail', '')) for e in errors]
    return any(PRED_TRANSIENT.search(d) for d in details) and not any(PRED_STOP.search(d) for d in details)


def required_source_failure(attempt):
    """Required-source errors only; optional Pred never controls core refresh health."""
    return any(not (CONFIG.get('pred_optional') and re.fullmatch(r'Pred\.gg(?: .*|)', str(e.get('source') or '')))
               for e in attempt.get('errors', []) if e.get('severity') == 'error')


def next_daily_at(now):
    boundary = daily_boundary(now) + dt.timedelta(days=1)
    return base.iso(boundary)


def next_expected_daily_at(state, now):
    """While the cloud waits for the Windows collector, today's attempt is still due: at the latest, the cloud's own
    collection when the grace period ends."""
    last = state.get('last_full_attempt_at')
    if last and utc_time(last) < daily_boundary(now) and waits_for_local_collector(state, now):
        return base.iso(daily_boundary(now) + dt.timedelta(hours=CONFIG.get('local_collector_daily_grace_hours', 5)))
    return next_daily_at(now)


def source_age_state(when, now=None):
    now = now or base.now_utc()
    try:
        hours = (now-utc_time(when)).total_seconds()/3600
        if hours < 0: return {'state': 'Unavailable', 'age_hours': None}
    except (AttributeError, TypeError, ValueError): return {'state': 'Unavailable', 'age_hours': None}
    return {'state': 'Current' if hours <= 30 else 'Aging' if hours <= 48 else 'Stale',
            'age_hours': round(hours, 2)}


def render_site(folder, out, state):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    now = base.now_utc()
    manifest = {'schema': 2, 'published_at': base.iso(now), 'app': {'version': base.VERSION},
                'default_bracket': CONFIG['default_bracket'],
                'schedule': {'daily_utc': CONFIG['daily_utc'], 'patch_check_hours': CONFIG['patch_check_hours']},
                'patch_check': state.get('patch_check', {}), 'cohorts': {},
                'last_verified_patch_check': state.get('last_verified_patch_check'),
                'last_full_attempt_at': state.get('last_full_attempt_at'),
                'next_expected_attempt_at': (state.get('required_retry') or {}).get('next_at') or next_expected_daily_at(state, now),
                'run_id': os.environ.get('GITHUB_RUN_ID'),
                'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'),
                'required_retry': state.get('required_retry', {})}
    manifest['local_collector'] = state.get('local_collector')
    if state.get('local_receipt_rejected'):
        manifest['local_receipt_rejected'] = state['local_receipt_rejected']
    manifest['collection_host'] = 'cloud' if not CONFIG.get('cloud_collection_paused_reason') else 'windows'
    manifest['source_pauses'] = {'pred': CONFIG['pred_collection_paused_reason']} if CONFIG.get('pred_collection_paused_reason') else {}
    # With an application token or credentials the collector reads Pred.gg's authorized API first (base.pred_source_fetch).
    api = base.pred_api_configured() and base.pred_api_approved()
    manifest['optional_sources'] = {'pred': {'mode': 'authorized_api_then_public_pages' if api else 'public_pages_only',
        'note': ('Pred.gg is optional. Use validated data from Pred.gg\'s API with an authorized application, or from its public pages if the API is unavailable. '
                 if api else 'Pred.gg is optional. Use validated data embedded in public pages when available; no API or account is required. ')
                + 'Access denials stop further requests. Other sources continue, and retained Pred.gg data keeps its original date.'}} if CONFIG.get('pred_optional') else {}
    manifest['collection_paused_reason'] = None if state.get('local_collector') else CONFIG.get('cloud_collection_paused_reason')
    for bracket in CONFIG['brackets']:
        bundle = load_publication(folder, bracket)
        attempt = state.get('attempts', {}).get(bracket, {})
        # The watchdog asks for no refresh when only optional Pred.gg data is missing. The bundle decides that too, and
        # the watchdog never sees it, so the publisher's own answer is published (watchdog.optional_pred_attempt).
        entry = {'label': bracket.capitalize() + '+', 'last_attempt': attempt, 'optional_pred_only': optional_pred_only(attempt, bundle)}
        if bundle:
            reviewed = base.review_saved_sources(bundle)
            if reviewed is not bundle:
                # Store the audited replay once; a guidance release never advances
                # the original collection or source fetch dates.
                bundle = store_review_replay(folder, bracket, bundle, reviewed)
            # 2.53.0: the phone's Meta screen leads with Pred.gg's latest movement; a bundle collected before 2.53.0
            # gets the same small digest here (its observations and dates are unchanged).
            bundle = base.with_scoped_movement(bundle)
            raw = json.dumps(bundle, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf8')
            digest = hashlib.sha256(raw).hexdigest()
            relative = 'bundles/' + bracket + '-' + digest + '.json'
            target = out / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            # Website delivery projection (audit item 11; the guide since 2.38.0): a compact core, the guide and
            # evidence annexes, verified to reproduce this exact bundle. The full bundle above stays published for compatibility and export.
            # The projection is an optimisation: if it cannot be built, this rank is published with its full
            # bundle only (the page loads that), never withheld.
            try:
                parts = projection.build(bundle)
                def publish_part(kind, raw):
                    part_digest = hashlib.sha256(raw).hexdigest()
                    part_path = 'bundles/' + bracket + '-' + kind + '-' + part_digest + '.json'
                    (out / part_path).write_bytes(raw)
                    return {'url': part_path, 'sha256': part_digest, 'bytes': len(raw)}
                entry['projection'] = {'version': projection.VERSION, 'core': publish_part('core', parts['core']),
                                       **{name: publish_part(name, parts[name]) for name in projection.PARTS},
                                       'heroes': {slug: publish_part('hero-' + slug, raw) for slug, raw in sorted(parts['heroes'].items())}}
            except Exception as error:
                entry.pop('projection', None)
                # Public: the projection's own refusals (they name bundle fields, never local paths); otherwise the type.
                entry['projection_error'] = ('ValueError: ' + str(error))[:300] if isinstance(error, ValueError) else type(error).__name__ + ' (details in the publication log)'
                print('::warning::' + bracket + ' evidence files were not published (' + type(error).__name__ + ': ' + str(error)[:500] + '); the site serves the full bundle for this rank.', flush=True)
            entry.update(url=relative, sha256=digest, generated_at=bundle['generated_at'],
                         patch=bundle.get('official', {}).get('live', {}).get('version'),
                         source_signature=live_signature(bundle.get('official', {})), status='available',
                         collection_status='complete' if base.bundle_is_complete(bundle)[0] else 'partial',
                         source_dates={k: ({'status': v.get('status'), 'fetched_at': v.get('fetched_at')}
                                           | ({'discontinued_after_patch': v['discontinued_after_patch']} if v.get('discontinued_after_patch') else {}))
                                       for k, v in bundle.get('sources', {}).items()})
            entry['collector'] = bundle.get('collector') or {'host': 'unrecorded', 'note': 'Collected before provenance was recorded (2.24.0 or earlier).'}
            statz = bundle.get('sources', {}).get('statz_hero_pages', {})
            if statz.get('status') == 'discontinued':
                core = {
                    'state': 'Discontinued',
                    'age_hours': source_age_state(statz.get('fetched_at'), now).get('age_hours'),
                    'updated_at': statz.get('fetched_at'),
                    'source': 'Statz hero pages',
                    'status': 'discontinued',
                    'discontinued_after_patch': statz.get('discontinued_after_patch') or base.statz_discontinued_after(bracket) or '1.18',
                    'retained': bool(statz.get('fetched_at')),
                }
            else:
                core = source_age_state(statz.get('fetched_at'), now)
                coverage = statz.get('coverage') if isinstance(statz.get('coverage'), dict) else {}
                gaps = bool(coverage.get('usable') and coverage.get('failed'))
                core.update(updated_at=statz.get('fetched_at'), source='Statz hero pages',
                            status='available' if statz.get('status') in ('ok','retained') or gaps else 'unavailable')
                if gaps:
                    # Fresh statistics with named gaps: the failed roles are listed, never filled in.
                    core['coverage'] = {key: coverage.get(key) for key in ('requested', 'ok', 'failed')}
                    entry['failed_roles'] = [{'slug': page.get('slug'), 'role': page.get('role')}
                                             for page in bundle.get('failed_pages') or []]
                if core['status'] == 'unavailable': core['state'] = 'Unavailable'
                core['retained'] = statz.get('status') == 'retained'
            entry['health'] = {'core_statistics': core,
                'mechanics': {'status': bundle.get('sources', {}).get('omeda_heroes', {}).get('status', 'unavailable'),
                              'updated_at': bundle.get('sources', {}).get('omeda_heroes', {}).get('fetched_at')},
                'guidance': {'status': bundle.get('guidance', {}).get('status', 'needs review'),
                             'reviewed_at': bundle.get('guidance', {}).get('reviewed_at'),
                             'next_review_at': bundle.get('guidance', {}).get('maintenance_review', {}).get('next_weekly_review')},
                'optional_pred': {'status': bundle.get('sources', {}).get('pred_scoped', {}).get('status', 'unavailable'),
                                  'updated_at': bundle.get('sources', {}).get('pred_scoped', {}).get('fetched_at')}}
        else:
            entry['status'] = 'unavailable'
        manifest['cohorts'][bracket] = entry
    # A failed first collection must never deploy an empty replacement over a working site.
    available = any(c['status'] == 'available' for c in manifest['cohorts'].values())
    default_entry = manifest['cohorts'].get(CONFIG['default_bracket'], {})
    manifest['health'] = dict(default_entry.get('health', {}),
        live_patch={'status': manifest['patch_check'].get('status'), 'version': manifest['patch_check'].get('version'),
                    'checked_at': manifest['patch_check'].get('checked_at')},
        last_attempt_at=state.get('last_full_attempt_at'), next_expected_attempt_at=manifest['next_expected_attempt_at'])
    held = held_ranks(folder, state)
    if held:
        manifest['deploy_held'] = {'ranks': held, 'reason': (state.get('live_recovery') or {}).get('reason')}
        print('::warning::Deployment held: the live site has ' + ('ranks' if held == ['*'] else ', '.join(held)) +
              ' that this run could not restore or replace; the working site stays up and the next run retries.', flush=True)
        available = False
    else:
        expired = expired_hold(folder, state)
        if expired:
            manifest['recovery_expired'] = expired
            print('::warning::The ' + str(expired['hold_hours']) + '-hour recovery hold ended with ' +
                  ', '.join('the live manifest' if r == '*' else r for r in expired['ranks']) +
                  ' still not restored or replaced; publishing anyway, and the watchdog opens an issue.', flush=True)
    output_flag('publishable', available)
    if not available:
        return manifest
    config = {'mode': 'static', 'tool_version': base.VERSION, 'manifest': 'manifest.json'}
    html = base.render_html(None, config)
    html = html.replace('</head>', '<meta name="predecessor-app-version" content="' + base.VERSION + '"></head>', 1)
    marker = '// START CLIENT'
    if html.count(marker) != 1:
        raise ValueError('UI startup marker changed; static adapter needs review')
    adapters = '\n'.join((ROOT / name).read_text(encoding='utf8') for name in ('rank_view.js', 'projection_client.js', 'static_client.js'))
    html = html.replace(marker, adapters + '\n' + marker, 1)
    (out / 'index.html').write_text(html, encoding='utf8')
    (out / '.nojekyll').write_text('', encoding='utf8')
    for name in ('app.webmanifest', 'sw.js'):
        (out / name).write_bytes((ROOT / name).read_bytes())
    icons = out / 'assets'; icons.mkdir(exist_ok=True)
    for name in ('app-icon-192.png', 'app-icon-512.png'):
        (icons / name).write_bytes((ROOT / 'assets' / name).read_bytes())
    # Self-hosted interface fonts (2.49.0) and their OFL licences; sw.js keeps the fonts for offline use.
    fonts = icons / 'fonts'; fonts.mkdir(exist_ok=True)
    for name in base.UI_FONTS + ('OFL-Barlow.txt', 'OFL-SairaCondensed.txt'):
        (fonts / name).write_bytes((ROOT / 'assets' / 'fonts' / name).read_bytes())
    write_json(out / 'manifest.json', manifest)
    prune_bundles(out, manifest, now)
    return manifest


# Checksum-named files render_site writes, and only those: <rank>-<sha256>.json (the full bundle) and
# <rank>-<part>-<sha256>.json, where the part is 'core', one of projection.PARTS or 'hero-<slug>' with a slug
# projection.SLUG accepts, and the rank is one of base.BRACKETS.
BUNDLE_NAME = re.compile(r'(?P<rank>[a-z]+)(?:-(?P<part>[a-z]+)|-hero-(?P<hero>.+?))?-[0-9a-f]{64}\.json')
# A hero slug as a file name part: hyphen-separated lower-case words, none of them a 64-hex digest, so 'hero---<sha>'
# and 'hero-<slug>-<sha>-<sha>' are never read as names render_site writes (Muse, PR #261).
HERO_FILE_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
DIGEST_WORD = re.compile(r'(?:^|-)[0-9a-f]{64}(?:-|$)')
BUNDLE_KEEP_DAYS = 7


def is_bundle_name(name):
    """True only for a file name render_site writes (see BUNDLE_NAME)."""
    m = BUNDLE_NAME.fullmatch(name)
    return bool(m) and m['rank'] in base.BRACKETS \
        and (m['part'] is None or m['part'] in ('core',) + projection.PARTS) \
        and (m['hero'] is None or (bool(projection.SLUG.fullmatch(m['hero'])) and bool(HERO_FILE_SLUG.fullmatch(m['hero']))
                                   and not DIGEST_WORD.search(m['hero'])))


FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def folder_attributes(folder):
    """Windows file attributes of the folder itself, not what it points to (0 where the platform has none)."""
    return getattr(os.lstat(folder), 'st_file_attributes', 0)


def linked_folder(folder):
    """True for a symlink or a Windows junction. Path.is_junction only exists from Python 3.12 and the installer
    accepts 3.10, so a reparse point in the folder's own attributes counts too (VERIFY-8, PR #261)."""
    if folder.is_symlink():
        return True
    junction = getattr(folder, 'is_junction', None)
    if callable(junction) and junction():
        return True
    return bool(folder_attributes(folder) & FILE_ATTRIBUTE_REPARSE_POINT)


def manifest_bundle_urls(value):
    """Every 'bundles/...' path the manifest names (full bundles, projection parts and hero files)."""
    if isinstance(value, dict):
        return set().union(*(manifest_bundle_urls(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(manifest_bundle_urls(v) for v in value)) if value else set()
    return {value} if isinstance(value, str) and value.startswith('bundles/') else set()


def prune_bundles(out, manifest, now=None, keep_days=BUNDLE_KEEP_DAYS):
    """Remove checksum-named files the new manifest no longer names, once they are more than keep_days old.

    The cloud renders into a fresh _site each run, but the Windows collector renders into the same
    .local-publisher/preview folder every three hours, so superseded files piled up (about 21 GB by
    Dec 2026). A file the manifest names is never removed, and render_site rewrites each named file,
    so its modification time is the last render that named it: a page opened on an earlier manifest
    keeps its files for keep_days. Only regular files with a name render_site writes are touched, and a
    file that cannot be inspected or removed (locked, inaccessible or vanished) is skipped, never fatal."""
    folder = Path(out) / 'bundles'
    removed = size = 0
    try:
        # A bundles folder that is itself a link or junction points somewhere render_site did not create: leave it.
        if not folder.is_dir() or linked_folder(folder):
            return {'removed': 0, 'bytes': 0}
        entries = list(folder.iterdir())
    except OSError:
        return {'removed': 0, 'bytes': 0}   # an unreadable folder is left for the next render
    referenced = {Path(url).name for url in manifest_bundle_urls(manifest)}   # every bundles/ path anywhere in it
    cutoff = (now or base.now_utc()).timestamp() - keep_days * 86400
    for path in entries:
        if path.name in referenced or not is_bundle_name(path.name):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mtime >= cutoff:
                continue
            path.unlink()
        except OSError:
            continue  # a locked, inaccessible or vanished file is left for the next render
        removed += 1; size += stat.st_size
    if removed:
        base.log('Removed %d superseded preview bundle files (%.1f MB) older than %d days.' % (removed, size / 1e6, keep_days))
    return {'removed': removed, 'bytes': size}


def run(folder, out, *, manual=False, preview_seeds=(), check_only=False):
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    state = load_state(folder, {'schema': 1, 'attempts': {}})
    configure_collector(folder / 'collector')
    if preview_seeds:
        for path in preview_seeds:
            # The same validation as production: a complete seed, or a validated independent update.
            clean = retain_publication(base.load_bundle(Path(path)), folder)
            if clean['bracket']['segment'] == CONFIG['default_bracket']:
                state['patch_check'] = patch_summary(clean.get('official', {}))
        # A seed is a dated preview, never a claim that a source was checked now.
        state['preview'] = True
        save_state(folder, state)
        return render_site(folder, out, state)
    started = time.perf_counter()
    original_fetch, original_official = base.http_get, base.fetch_official
    base.http_get = RunFetchCache(original_fetch)
    try:
        base.log('Checking official release notes and embedded hotfixes before deciding on a full collection…')
        try:
            official = original_official()
        except Exception as error:
            official = {'status': 'failed', 'checked_at': base.iso(base.now_utc()), 'error': str(error)}
        previous_signature = state.get('patch_check', {}).get('signature') or state.get('last_attempted_signature')
        signature = live_signature(official)
        if previous_signature and signature and previous_signature != signature:
            state['patch_transition_at'] = base.iso(base.now_utc())
        state['patch_check'] = patch_summary(official)
        if signature:
            state['last_verified_patch_check'] = copy.deepcopy(state['patch_check'])
        now = base.now_utc()
        paused = CONFIG.get('cloud_collection_paused_reason')
        output_flag('collection_paused', bool(paused and not state.get('local_collector')))
        reason = None if check_only or paused else collection_reason(state, official, now, manual)
        release = os.environ.get('COLLECTION_RELEASE')
        if release and not check_only and not paused and state.get('collection_release') != release:
            reason = 'Release cloud verification'
        day = now.astimezone(UTC).date().isoformat()
        output_flag('maintenance_record', state.get('maintenance_day') != day)
        state['maintenance_day'] = day
        if reason:
            if release: state['collection_release'] = release
            changed_patch = live_signature(official) != state.get('last_attempted_signature')
            prior_retry_count = int((state.get('required_retry') or {}).get('attempts') or 0)
            retry_count = (prior_retry_count + 1 if reason == 'Automatic required-source retry'
                           else prior_retry_count if reason == PRED_RETRY else 0)
            pred_count = int((state.get('pred_retry') or {}).get('attempts') or 0) + 1 if reason == PRED_RETRY else 0
            state['last_full_attempt_at'] = base.iso(now)
            state['last_attempted_signature'] = live_signature(official)
            state['blocked_in_last_full'] = False
            state['required_retry'] = {'pending': True, 'blocked': False, 'attempts': retry_count,
                'next_at': base.iso(now + dt.timedelta(hours=CONFIG.get('required_retry_hours', 3)))}
            if reason == PRED_RETRY:   # counted before the slow work, so a crash cannot repeat a numbered retry
                state['pred_retry'] = {**(state.get('pred_retry') or {}), 'attempts': pred_count}
            # Checkpoint before any slow work. A crash cannot cause a retry storm.
            for bracket in CONFIG['brackets']:
                state['attempts'][bracket] = {'at': base.iso(now), 'status': 'interrupted',
                    'reason': reason, 'errors': [{'source': 'Daily collection', 'severity': 'error',
                    'detail': 'This collection did not finish. The last successful data is retained.'}]}
            save_state(folder, state)
            base.fetch_official = lambda **kwargs: copy.deepcopy(official)
            for bracket in CONFIG['brackets']:
                attempt = state['attempts'][bracket]
                try:
                    previous = load_publication(folder, bracket)
                    if previous:
                        name = 'last_successful_' if base.bundle_is_complete(previous)[0] else 'last_available_'
                        base.save_bundle(previous, base.DATA_DIR / (name + bracket + '.json'))
                    bundle = base.collect_bundle(dict(base.DEFAULT_SETTINGS, bracket=bracket, open_browser=False,
                                                       pred_collection_paused_reason=CONFIG.get('pred_collection_paused_reason'),
                                                       force_history_refresh=changed_patch or manual),
                                                 lambda message: base.log(bracket + ': ' + message))
                    bundle['collector'] = collector_identity()
                    # Retained partitions keep their original dates; name who collected each one (recorded when it was
                    # retained), not only who assembled this bundle.
                    sources, kept = bundle.get('sources') or {}, bundle.get('retained_sources') or {}
                    # omeda.city kits and items can be kept from different collections; the kits' collector is named first.
                    origin = {name: (kept.get(name) or kept.get(name + '_items') or {}).get('collector') or 'unrecorded'
                              for name, keys in (('statz', ('statz_tierlist', 'statz_hero_pages')), ('pred', ('pred_scoped', 'pred_game_data')), ('omeda', ('omeda_heroes', 'omeda_items')))
                              if any((sources.get(k) or {}).get('status') == 'retained' or (name == 'statz' and (sources.get(k) or {}).get('status') == 'discontinued' and (sources.get(k) or {}).get('fetched_at')) for k in keys)}
                    if origin:
                        bundle['collector']['retained_from'] = {k: (v if v in COLLECTOR_HOSTS else 'unrecorded') for k, v in origin.items()}
                    complete, why = base.bundle_is_complete(bundle)
                    pages = (bundle.get('sources') or {}).get('statz_hero_pages') or {}
                    if not complete and pages.get('failed') and pages.get('status') != 'discontinued' and not any(e.get('severity') == 'error' and str(e.get('source', '')).startswith('statz.gg hero pages') for e in bundle.get('errors', [])):
                        # A tolerated gap is still a required-source failure: it is named, retried and reported the
                        # same way whether or not Pred.gg is also unavailable, while the collected roles publish.
                        bundle.setdefault('errors', []).append({'source': 'statz.gg hero pages', 'severity': 'error',
                            'detail': '%d of %d hero/role pages failed. The collected roles were published; the failed roles have no hero-page statistics until a later collection succeeds.' % (pages['failed'], pages.get('requested') or 0)})
                    if not complete and not any(e.get('severity') == 'error' for e in bundle.get('errors', [])):
                        # A small Statz gap may have only per-page warnings. Name
                        # the structural failure before persisting valid Pred data.
                        bundle.setdefault('errors', []).append({'source': 'Collection validation',
                            'severity': 'error', 'detail': why})
                    attempt.update(at=base.iso(base.now_utc()), status='ok' if complete else 'failed',
                                   seconds=bundle.get('timings', {}).get('cold_refresh_secs'),
                                   errors=[e for e in bundle.get('errors', []) if e.get('severity') == 'error'])
                    if complete:
                        retain_success(bundle, folder)
                        base.save_bundle(public_bundle(bundle), base.DATA_DIR / ('last_successful_' + bracket + '.json'))
                    elif base.bundle_is_publishable(bundle):
                        retain_publication(bundle, folder)
                        base.save_bundle(public_bundle(bundle), base.DATA_DIR / ('last_available_' + bracket + '.json'), False)
                        attempt['status'] = 'partial'
                    elif not attempt['errors']:
                        attempt['errors'] = [{'source': 'Collection validation', 'severity': 'error', 'detail': why}]
                except Exception as error:
                    attempt.update(status='failed', errors=[{'source': 'Collection: ' + bracket,
                                   'severity': 'error', 'detail': str(error)}])
                state['blocked_in_last_full'] = state['blocked_in_last_full'] or required_source_block(attempt)
                save_state(folder, state)
            state['last_full_seconds'] = round(time.perf_counter() - started, 2)
            state['blocked_in_last_full'] = any(required_source_block(a) for a in state['attempts'].values())
            required_failed = any(required_source_failure(a) for a in state['attempts'].values())
            retry_limit = int(CONFIG.get('required_retry_limit', 2))
            retry_pending = required_failed and not state['blocked_in_last_full'] and retry_count < retry_limit
            state['required_retry'] = {'pending': retry_pending, 'blocked': state['blocked_in_last_full'],
                'attempts': retry_count, 'limit': retry_limit,
                'next_at': base.iso(now + dt.timedelta(hours=CONFIG.get('required_retry_hours', 3))) if retry_pending else None,
                'reason': 'A required source failed transiently; successful dated data remains published.' if retry_pending else
                          'A required source blocked collection; wait for the next daily window.' if state['blocked_in_last_full'] else None}
            if all(attempt_satisfied(state['attempts'].get(k, {}), load_publication(folder, k)) for k in CONFIG['brackets']):
                state['last_completed_signature'] = signature
                state['required_retry'] = {'pending': False, 'blocked': False, 'attempts': retry_count,
                                           'limit': retry_limit, 'next_at': None, 'reason': None}
            # Pred.gg is read only by the Windows collector, so only it retries Pred.gg the same day (2.53.3); the daily
            # collection alone used to leave a dropped Pred.gg request unrecovered until the next day.
            pred_limit = int(CONFIG.get('pred_retry_limit', 4))
            pred_pending = (COLLECTOR_HOST == 'windows' and pred_count < pred_limit
                            and any(pred_retryable(a) for a in state['attempts'].values()))
            state['pred_retry'] = {'pending': pred_pending, 'attempts': pred_count, 'limit': pred_limit,
                'next_at': base.iso(now + dt.timedelta(hours=CONFIG.get('pred_retry_hours', 2.5))) if pred_pending else None}
            output_flag('full_attempt', True)
        else:
            base.log('Statistics collection paused: ' + paused if paused else
                     'Official-only maintenance check; no statistics requested.' if check_only else
                     'No daily update due and no changed live patch. Retaining the original sample dates.')
        save_state(folder, state)
        report = publication_report(state)
        write_json(folder / 'publication-report.json', report)
        base.log('Publication diagnostic: ' + json.dumps(report, ensure_ascii=False))
        manifest = render_site(folder, out, state)
        failed = official.get('status') != 'verified' or ((not paused or bool(state.get('local_collector'))) and any(
            not attempt_satisfied(a, load_publication(folder, k)) for k, a in state.get('attempts', {}).items()))
        optional_missing = [k for k, a in state.get('attempts', {}).items() if optional_pred_only(a, load_publication(folder, k))]
        if optional_missing:
            base.log('Optional Pred.gg unavailable for '+', '.join(optional_missing)+'. Required sources validated; source gaps and original dates remain visible.')
        output_flag('source_failed', failed)
        base.log(json.dumps({'full_collection_reason': reason, 'seconds': round(time.perf_counter()-started, 2),
                             'available_cohorts': [k for k, v in manifest['cohorts'].items() if v['status']=='available'],
                             'source_failed': failed}))
        return manifest
    finally:
        base.http_get, base.fetch_official = original_fetch, original_official


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=ROOT / '.cloud-state')
    parser.add_argument('--output', type=Path, default=ROOT / '_site')
    parser.add_argument('--manual', action='store_true')
    parser.add_argument('--diagnose-pred', action='store_true', help='Maintenance: inspect one public Pred.gg response without collecting statistics')
    parser.add_argument('--check-only', action='store_true', help='Developer/maintenance check of official notes without statistical collection')
    parser.add_argument('--preview-seed', type=Path, action='append', default=[])
    parser.add_argument('--import-public-seed', type=Path, action='append', default=[])
    parser.add_argument('--restore-live', metavar='SITE_URL', help='Only when the state is missing, invalid or has ranks pending: restore it from the live publication, then exit')
    args = parser.parse_args()
    if args.restore_live:
        print(json.dumps(restore_from_live(args.state_dir, args.restore_live.rstrip('/') + '/')))
        return 0
    if args.diagnose_pred:
        if args.manual or args.check_only or args.preview_seed:
            parser.error('--diagnose-pred cannot be combined with collection or preview flags')
        diagnose_pred(args.state_dir)
        return 0
    if args.manual and args.check_only: parser.error('--manual and --check-only cannot be combined')
    for path in args.import_public_seed:
        import_public_seed(path, args.state_dir)
    result = run(args.state_dir, args.output, manual=args.manual, preview_seeds=args.preview_seed, check_only=args.check_only)
    return 0 if any(c['status']=='available' for c in result['cohorts'].values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
