"""Every input field, given every wrong value (PRED-M11, PR #241).

Three reviews in a row found one more field that some reader used unchecked: a wrong type stopped the run, or read as
"empty", "healthy" or "allowed". A second model traced this to field-by-field checks, so these tests walk every field a
reader uses, set it to each JSON type, null, missing and a date in 2099, and state the one rule: unknown never clears an
alert, never asks for a refresh and never lifts a hold.
"""
import copy
import datetime as dt
import http.client
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import import_local_feed as feed
import predecessor_meta as base
import pred_api
import static_publish as sp
import watchdog
from tests.test_static_independent_sources import partial
from tests.test_static_state_recovery import GOLD_AT, SILVER_AT, SITE, bundles, live_site
from tests.test_static_watchdog import NOW, FakeIssues, ids, iso, manifest

FUTURE = '2099-01-01T00:00:00+00:00'
MISSING = object()
VALUES = {'text': 'x', 'empty text': '', 'zero': 0, 'number': 5, 'negative': -1, 'fraction': 1.5, 'true': True, 'false': False,
          'list': ['x'], 'empty list': [], 'object': {'x': 1}, 'empty object': {}, 'null': None, 'missing': MISSING, 'future': FUTURE}
QUEUE = {'rechecks': [], 'packets': []}


def paths(fields, prefix=()):
    for key, kind in fields.items():
        yield prefix + (key,)
        if isinstance(kind, dict):
            yield from paths(kind, prefix + (key,))


def every_path():
    return (list(paths(watchdog.MANIFEST_FIELDS)) + [('cohorts', 'gold')]
            + [('cohorts', 'gold') + p for p in paths(watchdog.COHORT_FIELDS)])


def changed(m, path, value):
    m = copy.deepcopy(m)
    at = m
    for key in path[:-1]:
        at = at.setdefault(key, {})
    if value is MISSING:
        at.pop(path[-1], None)
    else:
        at[path[-1]] = copy.deepcopy(value)
    return m


def in_trouble():
    """A live manifest in which almost every target is missed and a refresh is due."""
    m = manifest(age=60, pred_age=60, collector_age=60, published_at=iso(9),
                 patch_check={'status': 'failed', 'checked_at': iso(9), 'error': 'x'},
                 recovery_expired={'ranks': ['silver'], 'since': iso(26), 'hold_hours': 24, 'reason': 'x'})
    m['cohorts']['silver'] = {'label': 'Silver+', 'status': 'unavailable', 'last_attempt': {}, 'optional_pred_only': False}
    m['cohorts']['gold'].update(optional_pred_only=False, last_attempt={
        'status': 'failed', 'at': iso(2), 'errors': [{'source': 'statz.gg hero pages', 'severity': 'error', 'detail': 'timeout'}]})
    return m


class LiveManifest(unittest.TestCase):
    def judge(self, m):
        problems = watchdog.check(m, QUEUE, NOW)
        unknown = watchdog.unknown_ids(m, QUEUE, {}, NOW)
        state = {'open': {pid: {'first_seen': iso(5)} for pid in watchdog.PROBLEMS}}
        return problems, unknown, watchdog.refresh_decision(m, problems, state, NOW)

    def test_no_wrong_value_stops_the_watchdog_or_clears_or_refreshes(self):
        start = in_trouble()
        problems, unknown, decision = self.judge(start)
        before = set(ids(problems))
        self.assertTrue(decision['dispatch'], decision)
        self.assertGreaterEqual(len(before), 7)
        for path in every_path():
            for name, value in VALUES.items():
                with self.subTest(field='.'.join(path), value=name):
                    m = changed(start, path, value)
                    problems, unknown, decision = self.judge(m)
                    api = FakeIssues([{'number': n, 'title': 't', 'body': '<!-- watchdog:%s -->' % pid} for n, pid in enumerate(sorted(before), 1)])
                    watchdog.sync_issues(problems, {'open': {}}, decision, api, NOW, unknown)
                    json.dumps(watchdog.next_state({}, problems, decision, NOW, unknown))
                    if not self.usable(path, value):
                        self.assertIn('manifest-fields', ids(problems))
                        self.assertFalse(decision['dispatch'])
                        self.assertEqual([c for c in api.calls if c[0] == 'close'], [])
                        self.assertEqual(watchdog.PROBLEMS - unknown - set(ids(problems)), {'site-unreachable'})

    @staticmethod
    def usable(path, value):
        """Whether the value is one the publisher can write there; written out here, not read from the watchdog."""
        key, text = path[-1], isinstance(value, str)
        if value is MISSING or value is None:
            never_absent = {('cohorts',), ('source_pauses',), ('required_retry',), ('next_expected_attempt_at',),
                            ('required_retry', 'pending'), ('required_retry', 'blocked'), ('required_retry', 'attempts'),
                            ('recovery_expired', 'ranks'), ('cohorts', 'gold', 'status'), ('cohorts', 'gold', 'last_attempt'),
                            ('cohorts', 'gold', 'last_attempt', 'status')}
            if value is MISSING:
                never_absent |= {('collection_paused_reason',), ('local_collector',)}
            else:
                never_absent |= {('cohorts', 'gold'), ('recovery_expired',)}
            return path not in never_absent
        if key in ('version', 'status', 'label', 'reason', 'source', 'collection_paused_reason'):
            return text
        if key in ('pending', 'blocked', 'optional_pred_only'):
            return isinstance(value, bool)
        if key in ('attempts', 'limit'):
            return type(value) is int and value >= 0
        if key == 'hold_hours':
            return type(value) in (int, float)
        if key == 'ranks':
            return value == ['x']
        if key == 'errors':
            return isinstance(value, list)
        if key.endswith('_at') or key == 'since':
            return False          # none of the values above is a real, past time
        if key in ('cohorts', 'source_pauses', 'app', 'patch_check', 'local_collector', 'health', 'core_statistics', 'source_dates',
                   'statz_hero_pages', 'pred_scoped'):
            return isinstance(value, dict)
        # An empty retry or attempt record says "none"; one that is filled must say what it is about.
        return value == {} and key in ('required_retry', 'last_attempt')

    def test_a_wrong_pause_is_never_no_pause(self):
        for field, values in (('source_pauses', ([], '', 0, False, 'pred', None, MISSING)),
                              ('collection_paused_reason', ([], 0, False, {}, MISSING)),
                              ('required_retry', ([], '', 0, False, None, MISSING))):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.judge(changed(in_trouble(), (field,), value))[2]['dispatch'])

    def test_a_malformed_collector_is_reported_not_raised(self):
        # Poller verify of PR #241 on d02b3ec.
        for value in ('x', 5, ['x'], True):
            problems, _, decision = self.judge(dict(manifest(), local_collector=value))
            self.assertEqual(ids(problems), ['collector-quiet', 'manifest-fields'])
            self.assertIn('local_collector', [p for p in problems if p['id'] == 'manifest-fields'][0]['details'][0])
            self.assertFalse(decision['dispatch'])

    def test_a_missing_rank_keeps_the_alerts_it_can_no_longer_answer(self):
        for cohorts in (dict(manifest()['cohorts'], gold={'status': 'unavailable'}), {k: v for k, v in manifest()['cohorts'].items() if k != 'gold'}):
            unknown = watchdog.unknown_ids(dict(manifest(), cohorts=cohorts), QUEUE, {}, NOW)
            self.assertEqual(unknown, {'stats-age', 'pred-age', 'attempt-failed', 'attempt-pred-only'})
        self.assertEqual(watchdog.unknown_ids(manifest(), QUEUE, {}, NOW), set())

    def test_two_newest_packets_with_one_time_are_both_judged(self):
        # Poller verify of PR #241 at 8678a76: the first of two with the same time decided alone.
        due, fine = {'id': 'due', 'review_due': True, 'generated_at': iso(30)}, {'id': 'fine', 'review_due': False, 'generated_at': iso(30)}
        for packets in ([due, fine], [fine, due]):
            self.assertEqual(ids(watchdog.check(manifest(), {'packets': packets}, NOW)), ['queue-overdue'])
        for packets in ([dict(due, review_due=None), fine], [fine, dict(due, review_due=None)]):
            self.assertEqual(watchdog.unknown_ids(manifest(), {'packets': packets}, {}, NOW), {'queue-overdue'})

    def test_a_queue_entry_dated_later_than_now_is_not_a_fresh_queue(self):
        for index in ({'rechecks': [{'id': 'x', 'first_queued_at': FUTURE}]}, {'packets': [{'id': 'x', 'review_due': True, 'generated_at': FUTURE}]},
                      {'packets': [{'id': 'x', 'review_due': 'yes', 'generated_at': iso(30)}]}, {'packets': [{'id': 'x', 'generated_at': iso(30)}]}):
            self.assertEqual(watchdog.unknown_ids(manifest(), index, {}, NOW), {'queue-overdue'}, index)

    def test_a_future_refresh_record_does_not_block_every_refresh(self):
        m = in_trouble()
        state = {'open': {'stats-age': {'first_seen': iso(5)}}, 'dispatches': [FUTURE]}
        self.assertTrue(watchdog.refresh_decision(m, watchdog.check(m, QUEUE, NOW), state, NOW)['dispatch'])
        self.assertEqual(watchdog.next_state(state, [], {'dispatch': False}, NOW)['dispatches'], [])

    def test_a_cut_off_download_reads_as_unreadable(self):
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b'{')
        with mock.patch.object(watchdog.urllib.request, 'urlopen', return_value=answer):
            self.assertIsNone(watchdog.fetch_json('https://example.test/m', attempts=1))

    def test_unreadable_files_never_stop_the_watchdog(self):
        folder = Path(tempfile.mkdtemp())
        for text in ('', '{', '[' * 200000, 'null', '[]', '"x"'):
            for name in ('state', 'm', 'i'):
                files = {'state': '{}', 'm': json.dumps(manifest()), 'i': json.dumps(QUEUE), name: text}
                for key, body in files.items():
                    (folder / key).write_text(body, encoding='utf-8')
                with self.subTest(file=name, text=text[:5]), mock.patch('sys.stdout', io.StringIO()):
                    self.assertEqual(watchdog.main(['--state', str(folder / 'state'), '--out', str(folder / 'next'),
                                                    '--manifest', str(folder / 'm'), '--review-index', str(folder / 'i')]), 0)


class PublisherAndWatchdogAgree(unittest.TestCase):
    """The watchdog reads what render_site writes: no field unreadable, and one answer on optional Pred.gg data."""
    def published(self, bundle, attempt):
        folder = Path(tempfile.mkdtemp())
        if bundle:
            sp.retain_publication(bundle, folder)
        state = {'attempts': {'gold': attempt}, 'last_full_attempt_at': base.iso(base.now_utc()), 'required_retry': {}}
        with mock.patch.object(sp, 'CONFIG', dict(sp.CONFIG, brackets=['gold'])), mock.patch.dict(watchdog.CONFIG, brackets=['gold']):
            return json.loads(json.dumps(sp.render_site(folder, folder / 'site', state))), sp.optional_pred_only(attempt, sp.load_publication(folder, 'gold'))

    def test_the_same_answer_with_a_fresh_and_without_a_fresh_statz_update(self):
        attempt = {'status': 'partial', 'at': base.iso(base.now_utc()), 'errors': [{'source': 'Pred.gg', 'severity': 'error', 'detail': 'HTTP 403'}]}
        for fresh in (True, False):
            with self.subTest(fresh=fresh), mock.patch.object(base, 'bundle_has_fresh_statz', return_value=fresh) if not fresh else mock.patch.object(sp, 'time', sp.time):
                m, publisher = self.published(partial() if fresh else None, attempt)
                self.assertEqual(publisher, fresh)
                self.assertIs(m['cohorts']['gold']['optional_pred_only'], fresh)
                now = dt.datetime.now(dt.timezone.utc)
                cohort = watchdog.clean_manifest(m, now)[0]['cohorts']['gold']
                self.assertEqual(watchdog.optional_pred_attempt(cohort, now), publisher)
                self.assertEqual(watchdog.clean_manifest(m, now)[1], [])

    def test_the_publisher_answer_decides_over_the_errors(self):
        # Poller verify of PR #241 on d02b3ec: Pred.gg errors alone read as optional while the publisher, without a
        # fresh Statz update, still needed a collection.
        m = manifest()
        m['cohorts']['gold']['last_attempt'] = {'status': 'partial', 'at': iso(2), 'errors': [{'source': 'Pred.gg', 'detail': '403'}]}
        for flag, found in ((True, 'attempt-pred-only'), (False, 'attempt-failed')):
            m['cohorts']['gold']['optional_pred_only'] = flag
            self.assertEqual(ids(watchdog.check(m, QUEUE, NOW)), [found])
        # A manifest published before the field: its errors and its Statz date.
        del m['cohorts']['gold']['optional_pred_only']
        self.assertEqual(ids(watchdog.check(m, QUEUE, NOW)), ['attempt-pred-only'])
        for record in ({'status': 'ok', 'fetched_at': iso(40)}, {'status': 'retained', 'fetched_at': iso(2)}, {'status': 'failed', 'fetched_at': None}):
            m['cohorts']['gold']['source_dates']['statz_hero_pages'] = record
            self.assertIn('attempt-failed', ids(watchdog.check(m, QUEUE, NOW)), record)


def damaged(get, change):
    m = json.loads(get(SITE + 'manifest.json'))
    change(m)
    return lambda u: json.dumps(m).encode() if u.endswith('manifest.json') else get(u)


class LiveRestore(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def quick_site(self):
        """Two small bundles kept in memory: validating the full seed again for every damaged value takes minutes."""
        stored = {}
        self.enterContext(mock.patch.object(sp, 'retain_publication', lambda b, f: stored.__setitem__((str(f), b['bracket']['segment']), b)))
        self.enterContext(mock.patch.object(sp, 'load_publication', lambda f, r: stored.get((str(f), r))))
        return live_site({r: {'generated_at': at, 'bracket': {'segment': r}} for r, at in (('gold', GOLD_AT), ('silver', SILVER_AT))})

    def site(self, change):
        return damaged(live_site(bundles()), change)

    def held(self):
        return sp.held_ranks(self.dir, sp.load_state(self.dir))

    def test_a_damaged_live_manifest_holds_and_never_lifts_a_hold(self):
        damage = {'no ranks': lambda m: m.update(cohorts={}), 'cohorts list': lambda m: m.update(cohorts=[]),
                  'all unavailable': lambda m: m.update(cohorts={'gold': {'status': 'unavailable'}})}
        for name, value in VALUES.items():
            if value is not MISSING:
                damage['every entry ' + name] = lambda m, v=value: m.update(cohorts={'gold': v, 'silver': v})
                damage['one entry ' + name] = lambda m, v=value: m['cohorts'].update(silver=v)
            damage['one status ' + name] = lambda m, v=value: m.update(cohorts=changed(m['cohorts'], ('silver', 'status'), v))
            damage['one date ' + name] = lambda m, v=value: m.update(cohorts=changed(m['cohorts'], ('silver', 'generated_at'), v))
        site = self.quick_site()
        for before in (None, {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'*': None}, 'since': base.iso(base.now_utc())}}):
            for name, change in damage.items():
                with self.subTest(name=name, saved=bool(before)):
                    self.dir = Path(tempfile.mkdtemp())
                    if before:
                        sp.write_json(self.dir / 'publication.json', before)
                    report = sp.restore_from_live(self.dir, SITE, fetch=damaged(site, change))
                    self.assertEqual(self.held(), ['*'])
                    self.assertIsNone(sp.state_problem(sp.read_json(self.dir / 'publication.json')))
                    if name.startswith('one '):
                        self.assertEqual(report['restored'], ['gold'])   # the rank it does describe is still restored

    def test_a_good_live_manifest_still_ends_the_hold(self):
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'*': None}, 'since': base.iso(base.now_utc())}})
        sp.restore_from_live(self.dir, SITE, fetch=self.site(lambda m: None))
        self.assertEqual(self.held(), [])
        self.assertNotIn('live_recovery', sp.load_state(self.dir))

    def test_a_signature_of_any_type_still_restores(self):
        site = self.quick_site()
        for name, value in VALUES.items():
            with self.subTest(value=name):
                self.dir = Path(tempfile.mkdtemp())
                def change(m):
                    m['cohorts'] = {k: changed(v, ('source_signature',), value) for k, v in m['cohorts'].items()}
                self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=damaged(site, change))['restored'], ['gold', 'silver'])
                state = sp.load_state(self.dir)
                self.assertEqual(state.get('last_attempted_signature'), value if isinstance(value, str) else None)

    def test_a_bundle_dated_later_than_now_is_not_restored(self):
        live = bundles(); live['silver']['generated_at'] = FUTURE
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(live))['restored'], ['gold'])
        self.assertEqual(self.held(), ['*'])


class FutureTimes(unittest.TestCase):
    def setUp(self):
        self.dir, self.feed = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())

    def test_a_saved_time_later_than_now_is_dropped(self):
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {'gold': {'status': 'ok', 'at': FUTURE}}, 'last_full_attempt_at': FUTURE,
                      'patch_transition_at': FUTURE, 'local_collector': {'checked_at': FUTURE, 'status': 'connected'},
                      'live_recovery': {'pending': {'silver': None}, 'since': FUTURE}})
        state = sp.load_state(self.dir)
        self.assertNotIn(FUTURE, json.dumps(state))
        self.assertEqual(state['live_recovery'], {'pending': {'silver': None}})
        self.assertEqual(sp.collection_reason(state, {}, base.now_utc()), 'Daily update')
        self.assertEqual(sp.collection_reason({'last_full_attempt_at': FUTURE}, {}, base.now_utc()), 'Daily update')

    def test_a_pending_rank_dated_later_than_now_can_still_be_restored(self):
        # Codex review of PR #241 at 8678a76: no real bundle is as new as 2099, so a successful restore kept the hold.
        # A rank whose own date was lost is held too, whatever is stored for it (Codex's check of PR #298).
        for pending, held in (({'silver': FUTURE}, ['*']), ({'gold': None, 'silver': FUTURE}, ['*', 'gold'])):
            sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': pending, 'since': base.iso(base.now_utc())}})
            self.assertEqual(sp.held_ranks(self.dir, sp.load_state(self.dir)), held)
            sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))
            self.assertEqual(sp.held_ranks(self.dir, sp.load_state(self.dir)), [])

    def test_a_hold_that_starts_later_than_now_still_ends(self):
        now = base.iso(base.now_utc())
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'silver': None}, 'since': FUTURE}})
        def down(url): raise OSError('offline')
        sp.restore_from_live(self.dir, SITE, fetch=down)
        state = sp.load_state(self.dir)
        self.assertGreaterEqual(sp.utc_time(state['live_recovery']['since']), sp.utc_time(now))
        later = base.now_utc() + dt.timedelta(hours=25)
        self.assertEqual(sp.held_ranks(self.dir, state, later), [])
        self.assertTrue(sp.expired_hold(self.dir, state, later))

    def receipt(self, **extra):
        (self.feed / 'collector.json').write_text(json.dumps(dict({'schema': 1, 'bundles': {}, 'checked_at': base.iso(base.now_utc())}, **extra)), encoding='utf8')
        return feed.import_feed(self.feed, self.dir)

    def test_a_receipt_dated_later_than_now_never_blocks_the_next_one(self):
        self.assertEqual(self.receipt(checked_at=FUTURE)['status'], 'rejected')
        self.assertEqual(self.receipt()['status'], 'connected')
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {}, 'local_collector': {'checked_at': FUTURE}, 'last_full_attempt_at': FUTURE})
        self.assertEqual(self.receipt()['status'], 'connected')
        self.receipt(last_full_attempt_at=FUTURE)
        self.assertIsNone(sp.load_state(self.dir).get('last_full_attempt_at'))

    def test_text_that_cannot_be_saved_is_rejected(self):
        # Poller verify of PR #241 at 8678a76: half a surrogate pair stopped the import when the state was written.
        result = self.receipt(attempts={'gold': {'status': 'failed', 'at': None, 'errors': [{'source': 'x', 'detail': '\ud800'}]}})
        self.assertEqual(result['status'], 'rejected')
        live = {'cohorts': {'gold': {'status': 'unavailable'}}, 'published_at': '\ud800'}
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'*': None}}})
        self.assertIn('Live manifest unavailable', sp.restore_from_live(self.dir, SITE, fetch=lambda u: json.dumps(live).encode())['error'])

    # Poller verify of PR #241 at 0376232. Everything json.loads accepts but a saved or published file cannot hold.
    UNSAVABLE = ('NaN', 'Infinity', '-Infinity', '1e999', '"\\ud800"', '[' * 200000)

    def test_no_value_a_browser_cannot_read_gets_in_through_any_file(self):
        for bad in self.UNSAVABLE:
            with self.subTest(bad=bad[:12]):
                receipt = {'schema': 1, 'bundles': {}, 'checked_at': base.iso(base.now_utc()), 'attempts': {'gold': {'status': 'ok', 'seconds': 'BAD'}}}
                (self.feed / 'collector.json').write_text(json.dumps(receipt).replace('"BAD"', bad), encoding='utf8')
                self.assertEqual(feed.import_feed(self.feed, self.dir)['status'], 'rejected')
                self.assertIn('Live manifest unavailable', sp.restore_from_live(Path(tempfile.mkdtemp()), SITE,
                              fetch=lambda url: ('{"cohorts": {}, "x": %s}' % bad).encode())['error'])
                for read in (base.strict_json, watchdog.strict_json):
                    with self.assertRaises(ValueError):
                        read('{"x": %s}' % bad)
                with self.assertRaises(ValueError):
                    base.pred_payloads('<script type="application/json" data-sveltekit-fetched>' + json.dumps({'status': 200, 'body': '{"data": {"x": %s}}' % bad}) + '</script>')
        with self.assertRaises(ValueError):
            sp.write_json(self.dir / 'x.json', {'x': float('nan')})
        self.assertFalse((self.dir / 'x.json').exists())
        for value in ('x', None):
            self.assertEqual(self.receipt(last_full_seconds=value)['status'], 'rejected' if value else 'connected')

    def test_a_cached_state_that_cannot_be_saved_again_is_recovered(self):
        site = live_site(bundles())
        for bad in self.UNSAVABLE:
            for field in ('"attempts": {"gold": {"status": "ok", "seconds": BAD}}', '"attempts": {}, "maintenance_day": BAD', '"attempts": {}, "BADKEY": 1'):
                with self.subTest(bad=bad[:12], field=field):
                    folder = Path(tempfile.mkdtemp())
                    if 'BADKEY' in field and not bad.startswith('"'):
                        continue
                    text = '{"schema": 1, %s}' % field.replace('"BADKEY"', bad).replace('BAD', bad)
                    (folder / 'publication.json').write_text(text, encoding='utf8')
                    self.assertIsNone(sp.load_state(folder))
                    self.assertTrue(list(folder.glob('publication.json.invalid-*')))
                    if field.endswith('BAD}}'):
                        self.assertEqual(sp.restore_from_live(folder, SITE, fetch=site)['restored'], ['gold', 'silver'])
                        sp.save_state(folder, sp.load_state(folder))

    def test_pending_ranks_outlive_a_state_that_is_otherwise_unusable(self):
        since = base.iso(base.now_utc() - dt.timedelta(hours=2))
        for bad in ({'attempts': None}, {'attempts': {'gold': {'status': 5}}}, {'attempts': {}, 'patch_check': [1]}, {'attempts': {}, 'x': float('nan')},
                    {'attempts': {}, 'x': '\ud800'}, {}):
            with self.subTest(bad=bad):
                folder = Path(tempfile.mkdtemp())
                record = {'pending': {'silver': SILVER_AT}, 'since': since, 'reason': 'x'}
                (folder / 'publication.json').write_text(json.dumps(dict({'schema': 1, 'live_recovery': record}, **bad)), encoding='utf8')
                state = sp.load_state(folder)
                self.assertEqual(state['live_recovery'], record)
                self.assertEqual(sp.held_ranks(folder, state), ['silver'])
                self.assertEqual(sp.load_state(folder), state)

    def test_the_schedule_returns_with_the_kept_recovery_record(self):
        since = base.iso(base.now_utc() - dt.timedelta(hours=2))
        site = live_site(bundles())
        sp.restore_from_live(self.dir, SITE, fetch=site)
        whole = sp.load_state(self.dir)
        sp.write_json(self.dir / 'publication.json', {'schema': 1, 'attempts': None, 'live_recovery': {'pending': {'silver': '2026-11-01T00:00:00Z', 'gold': GOLD_AT}, 'since': since}})
        sp.restore_from_live(self.dir, SITE, fetch=site)
        state = sp.load_state(self.dir)
        for key in ('attempts', 'last_full_attempt_at', 'patch_check', 'last_completed_signature'):
            self.assertEqual(state[key], whole[key], key)
        self.assertEqual(state['live_recovery']['since'], since)

    def test_no_attempt_in_the_live_manifest_can_end_a_hold(self):
        # A restored rank's attempt of the wrong shape was saved as it was; the next run then set the whole state
        # aside, and with it a pending rank the live site no longer lists, so the site deployed without that rank.
        since = base.iso(base.now_utc() - dt.timedelta(hours=2))
        site = live_site(bundles())
        # Which values of each field are wrong is test_whatever_is_saved_can_be_loaded_again; here one of each, end to end.
        for pending in (True, False):
            for key, value in (('status', 5), ('at', 'not a date'), ('reason', [1]), ('seconds', 'x'), ('errors', 'x')):
                if pending or key == 'status':
                    with self.subTest(pending=pending, key=key):
                        def fetch(url):
                            raw = site(url)
                            if not url.endswith('manifest.json'):
                                return raw
                            live = json.loads(raw)
                            live['cohorts']['gold']['last_attempt'] = {key: value}
                            live['cohorts']['silver'] = {'status': 'unavailable'}
                            return json.dumps(live).encode()
                        folder = Path(tempfile.mkdtemp())
                        if pending:
                            sp.write_json(folder / 'publication.json', {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'gold': GOLD_AT, 'silver': SILVER_AT}, 'since': since}})
                        sp.restore_from_live(folder, SITE, fetch=fetch)
                        self.assertEqual(sp.load_publication(folder, 'gold')['generated_at'], GOLD_AT)
                        self.assertIsNone(sp.state_problem(json.loads((folder / 'publication.json').read_text(encoding='utf8'))))
                        state = sp.load_state(folder)
                        self.assertEqual(sp.held_ranks(folder, state), ['silver'] if pending else [])
                        self.assertEqual((state.get('live_recovery') or {}).get('since'), since if pending else None)

    def test_whatever_is_saved_can_be_loaded_again(self):
        good = {'schema': 1, 'attempts': {'gold': {'status': 'ok'}}, 'live_recovery': {'pending': {'silver': None}, 'reason': 'x'}}
        for key in sp.STATE_OBJECTS + sp.STATE_TIMES + ('maintenance_day', 'last_full_seconds', 'local_collector'):
            for value in list(VALUES.values()) + [float('nan'), '\ud800', {'pending': {'gold': '\ud800'}}, {'x': [float('inf')]}]:
                if value is MISSING:
                    continue
                with self.subTest(key=key, value=value):
                    sp.save_state(self.dir, dict(copy.deepcopy(good), **{key: copy.deepcopy(value)}))
                    state = sp.load_state(self.dir)
                    self.assertTrue(state['live_recovery']['pending'])
                    if key != 'attempts':
                        self.assertEqual(state['attempts'], good['attempts'])
        for key in ('status', 'at', 'reason', 'seconds', 'errors'):
            for value in list(VALUES.values()) + [float('nan'), '\ud800']:
                if value is not MISSING:
                    with self.subTest(attempt=key, value=value):
                        sp.save_state(self.dir, dict(copy.deepcopy(good), attempts={'gold': {key: copy.deepcopy(value)}, 'silver': {'status': 'ok'}}))
                        state = sp.load_state(self.dir)
                        self.assertEqual(state['live_recovery'], good['live_recovery'])
                        self.assertEqual(state['attempts']['silver'], {'status': 'ok'})
        self.assertFalse(list(self.dir.glob('publication.json.invalid-*')))

    def test_a_deeply_nested_receipt_is_rejected(self):
        (self.feed / 'collector.json').write_text('[' * 200000, encoding='utf8')
        self.assertEqual(feed.import_feed(self.feed, self.dir)['status'], 'rejected')


class PredAccess(unittest.TestCase):
    def test_only_a_refusal_counts_as_refused_credentials(self):
        for status in (400, 401, 403, 429, 500, 502, 503):
            for body in (b'<html>', b'{"error": ["x"]}', b'[]', b'{"error": "invalid_client"}'):
                def post(b, h, status=status, body=body):
                    raise urllib.error.HTTPError('u', status, 'x', {}, io.BytesIO(body))
                with self.subTest(status=status, body=body), self.assertRaises(pred_api.PredApiError) as caught:
                    pred_api.client_credentials_token('i', 's', post=post)
                self.assertEqual(isinstance(caught.exception, pred_api.PredApiUnauthorized), status in (400, 401, 403))
                self.assertEqual(caught.exception.code, status)

    def test_an_outage_is_not_remembered_as_a_refusal(self):
        folder = Path(tempfile.mkdtemp())
        env = {'PRED_API_CLIENT_ID': 'i', 'PRED_API_CLIENT_SECRET': 's'}
        with mock.patch.object(base, 'DATA_DIR', folder), mock.patch.object(base, 'pred_api_approved', return_value=True), \
                mock.patch.object(base, 'http_get', return_value=('public', 200, 0)):
            for status, kept in ((503, False), (401, True)):
                with mock.patch.object(pred_api, '_post', return_value=(status, b'{}')):
                    base.pred_source_fetch(env)('https://pred.gg/heroes')
                self.assertEqual((folder / 'pred-api-denied.json').exists(), kept)

    def test_a_damaged_access_stop_still_stops(self):
        for name, value in list(VALUES.items()) + [('other status', {'status': 'ok'}), ('list status', {'status': ['blocked']}), ('no reason', {'status': 'blocked'})]:
            folder = Path(tempfile.mkdtemp())
            (folder / 'public-access.json').write_text('' if value is MISSING else json.dumps(value), encoding='utf-8')
            fetch = mock.Mock()
            pages = base.PredPages(cache_dir=folder, fetch=fetch)
            with self.subTest(value=name), self.assertRaisesRegex(base.FetchError, 'No request was sent'):
                pages.get('https://pred.gg/heroes')
            fetch.assert_not_called()

    def test_an_embedded_response_of_any_shape_is_a_named_failure(self):
        for name, value in VALUES.items():
            if value is MISSING:
                continue
            for outer in (value, {'status': 200, 'body': value}, {'status': 200, 'body': json.dumps(value)}):
                page = '<script type="application/json" data-sveltekit-fetched>' + json.dumps(outer) + '</script>'
                with self.subTest(value=name), self.assertRaises(ValueError):
                    base.pred_payloads(page)


    def test_a_deeply_nested_answer_is_a_named_failure(self):
        # Poller verify of PR #241 at 8678a76.
        deep = '[' * 200000
        for call in (lambda: pred_api.client_credentials_token('i', 's', post=lambda *a: (200, deep)),
                     lambda: pred_api.graphql('q', post=lambda *a: (200, deep)),
                     lambda: base.pred_payloads('<script type="application/json" data-sveltekit-fetched>' + deep + '</script>'),
                     lambda: base.pred_payloads('<script type="application/json" data-sveltekit-fetched>' + json.dumps({'status': 200, 'body': deep}) + '</script>')):
            with self.assertRaises(ValueError):
                call()


class OmedaItems(unittest.TestCase):
    def collect(self, **extra):
        row = dict({'id': 7, 'slug': 'a-item', 'display_name': 'A Item'}, **{k: v for k, v in extra.items() if v is not MISSING})
        def get(url, *a, **k):
            if url.endswith('items.json'):
                return json.dumps([row]), 200, 0.1
            raise base.FetchError('offline')
        with mock.patch.object(base, 'DATA_DIR', Path(tempfile.mkdtemp())), mock.patch.object(base, 'http_get', get), \
                mock.patch.object(base, 'fetch_official', lambda **k: {'status': 'failed', 'error': 'x', 'checked_at': base.iso(base.now_utc())}), \
                mock.patch.object(base, 'statz_discontinued_after', lambda b: '1.18'), \
                mock.patch.object(base, 'enrich_bundle', lambda bundle, official: bundle):
            return base.collect_bundle(dict(base.DEFAULT_SETTINGS, bracket='paragon'))['items']['a-item']

    def test_a_wrong_effect_never_stops_the_collection(self):
        good = {'name': 'Passive', 'menu_description': 'text', 'condition': None}
        for name, value in VALUES.items():
            with self.subTest(value=name):
                self.assertEqual([e for e in self.collect(effects=value)['effects'] if e['name']], [])
        for value in (5, None, 'x', ['x'], {'name': 'Passive', 'menu_description': 5, 'condition': ['x']}):
            effects = self.collect(effects=[value, good])['effects']
            self.assertEqual(effects[-1]['text'], 'text')
        self.assertIsNone(self.collect(image=5)['image_url'])

    def test_a_wrong_effect_in_a_saved_item_never_stops_the_retention(self):
        # Codex review of PR #241 at 8678a76.
        folder, now = Path(tempfile.mkdtemp()), base.iso(base.now_utc())
        for name, value in VALUES.items():
            item = changed({'name': 'A', 'source': 'omeda.city/items.json'}, ('effects',), value)
            (folder / 'last_available_gold.json').write_text(json.dumps({
                'schema': 3, 'bracket': {'segment': 'gold'}, 'generated_at': now, 'items': {'a-item': item},
                'sources': {'omeda_items': {'status': 'ok', 'fetched_at': now}}, 'omeda_items': {'7': {'slug': 'a-item', 'display_name': 'A'}}}), encoding='utf-8')
            with self.subTest(value=name), mock.patch.object(base, 'DATA_DIR', folder):
                self.assertEqual(base.previous_omeda_items('gold')['items'][0]['effects'], [])

    def test_a_damaged_saved_file_is_skipped(self):
        folder = Path(tempfile.mkdtemp())
        for key in ('sources', 'retained_sources', 'collector'):
            for name, value in VALUES.items():
                saved = {'schema': 3, 'bracket': {'segment': 'gold'}, 'generated_at': base.iso(base.now_utc()), key: None if value is MISSING else value}
                (folder / 'last_available_gold.json').write_text(json.dumps(saved), encoding='utf-8')
                with self.subTest(key=key, value=name), mock.patch.object(base, 'DATA_DIR', folder):
                    self.assertIsNone(base.previous_omeda_items('gold'))


if __name__ == '__main__':
    unittest.main()
