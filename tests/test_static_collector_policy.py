"""Offline clock, publication and notification regressions for collector compatibility."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector_build as build
import import_local_feed as importer
import local_updater as updater
import owner_alerts
import package_source
import static_publish as p
import watchdog
from test_static_publish import NOW, bundle, official
from test_static_watchdog import NOW as WATCH_NOW, FakeIssues, ids, iso, manifest

RULE_FILES = ('static_publish.py', 'local_updater.py')


class CollectionRules(unittest.TestCase):
    def test_public_rules_and_settings_are_separate_from_the_reader_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in (*RULE_FILES, *build.FILES):
                (root / name).write_bytes(b'original\n')
            config = root / 'free_hosting.json'
            p.write_json(config, p.CONFIG)
            self.assertFalse(set((*RULE_FILES, config.name)) - set(package_source.FILES))
            readers = build.identity(p.base.VERSION, root)
            rules = build.collection_identity(root)
            self.assertRegex(rules, r'^[0-9a-f]{64}$')
            for name in RULE_FILES:
                with self.subTest(name=name):
                    (root / name).write_bytes(b'changed\n')
                    self.assertNotEqual(build.collection_identity(root), rules)
                    self.assertEqual(build.identity(p.base.VERSION, root), readers)
                    (root / name).write_bytes(b'original\r\n')
                    self.assertEqual(build.collection_identity(root), rules)
            for key, value in (('daily_utc', '04:30'), ('patch_window_hours', 99), ('patch_check_hours', 4),
                               ('required_retry_limit', 42), ('pred_retry_hours', 18), ('brackets', ['gold']),
                               ('local_collector_daily_grace_hours', 12), ('cloud_collection_paused_reason', 'hold'),
                               ('pred_collection_paused_reason', 'hold'), ('pred_api_approved', True),
                               ('pred_optional', False), ('pred_access_mode', 'changed')):
                with self.subTest(key=key):
                    p.write_json(config, {**p.CONFIG, key: value})
                    self.assertNotEqual(build.collection_identity(root), rules)
                    self.assertEqual(build.identity(p.base.VERSION, root), readers)
            config.write_text(json.dumps(dict(p.CONFIG, budget='other', review_auto_merge=True,
                                             pred_api_note='edited'), indent=2, sort_keys=True))
            self.assertEqual(build.collection_identity(root), rules)

    def test_unreadable_or_incomplete_collection_inputs_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in RULE_FILES:
                (root / name).write_bytes(b'rules')
            self.assertIsNone(build.collection_identity(root))
            for raw in (b'{', b'\xff', b'[]', b'{}'):
                (root / 'free_hosting.json').write_bytes(raw)
                self.assertIsNone(build.collection_identity(root))
            p.write_json(root / 'free_hosting.json', p.CONFIG)
            (root / 'static_publish.py').unlink()
            self.assertIsNone(build.collection_identity(root))


class CloudClock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.feed = self.root / 'feed'
        self.enterContext(patch.dict(p.CONFIG, brackets=['gold']))
        self.enterContext(patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}))
        local = self.root / 'windows'
        p.retain_success(dict(bundle(), collector={'host': 'windows'}), local)
        p.write_json(local / 'publication.json', {
            'patch_check': p.patch_summary(official()), 'last_full_attempt_at': NOW.isoformat(),
            'last_full_seconds': 9, 'attempts': {'gold': {'status': 'ok', 'at': NOW.isoformat(), 'errors': []}}})
        self.receipt = updater.export_feed(local, self.feed)
        self.later = NOW + dt.timedelta(minutes=10)
        self.yesterday = (NOW - dt.timedelta(days=1)).isoformat()

    def send(self, cloud, receipt, replay=False):
        if not replay:
            p.write_json(cloud / 'publication.json', {
                'last_full_attempt_at': self.yesterday, 'last_full_seconds': 31, 'attempts': {},
                'last_attempted_signature': p.live_signature(official())})
        p.write_json(self.feed / 'collector.json', receipt)
        result = importer.import_feed(self.feed, cloud)
        self.assertEqual(result['results']['gold'], 'retained newer or identical bundle' if replay else 'imported')
        data = p.load_publication(cloud, 'gold')
        self.assertEqual(data['collector']['host'], 'windows')
        self.assertEqual(data['sources'], bundle()['sources'])
        return p.read_json(cloud / 'publication.json')

    def test_matching_readers_without_reported_rules_cannot_set_the_clock(self):
        self.receipt.pop('collection_sha256', None)
        cloud = self.root / 'legacy'
        for replay in (False, True):
            with self.subTest(replay=replay):
                state = self.send(cloud, self.receipt, replay=replay)
                self.assertEqual(state['local_collector']['build_status'], 'matches-source')
                self.assertEqual((state['last_full_attempt_at'], state['last_full_seconds']), (self.yesterday, 31))
                self.assertEqual(p.collection_reason(state, official(), self.later), 'Daily update')

    def test_rule_mismatch_missing_or_malformed_keeps_data_but_never_grace_or_clock(self):
        digest = self.receipt['collection_sha256']
        self.assertEqual(digest, build.collection_identity())
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        for name, value, expected in (('legacy', None, 'unknown'), ('malformed', {'machine': 'private-id'}, 'unknown'),
                                      ('short', 'a' * 63, 'unknown'), ('different', '0' * 64, 'different-rules'),
                                      ('matching', digest, 'matches-rules')):
            with self.subTest(name=name):
                cloud = self.root / name
                incoming = dict(self.receipt, collection_sha256=value, collection_status='matches-rules')
                if value is None:
                    incoming.pop('collection_sha256')
                state = self.send(cloud, incoming)
                matches = expected == 'matches-rules'
                self.assertEqual(state['last_full_attempt_at'], NOW.isoformat() if matches else self.yesterday)
                self.assertEqual(state['last_full_seconds'], 9 if matches else 31)
                self.assertEqual(p.waits_for_local_collector(state, self.later), matches)
                self.assertEqual(p.collection_reason(state, official(), self.later), None if matches else 'Daily update')
                saved = state['local_collector']
                self.assertEqual(saved['collection_status'], expected)
                self.assertEqual(saved['collection_sha256'], None if expected == 'unknown' else value)
                saved['collection_status'] = 'matches-rules'
                self.assertEqual(p.waits_for_local_collector(state, self.later), matches)
                m = p.render_site(cloud, cloud / 'site', state)
                self.assertEqual(m['local_collector']['build_status'], 'matches-source')
                self.assertEqual(m['local_collector']['collection_status'], expected)
                self.assertIn('collection rules', m['local_collector']['build_summary'])
                self.assertNotIn('private-id', json.dumps(m))
                self.assertNotIn('private-id', (cloud / 'publication.json').read_text(encoding='utf8'))

    def test_unreadable_current_rules_never_qualify(self):
        with patch.object(build, 'collection_identity', return_value=None):
            state = self.send(self.root / 'cloud', self.receipt)
            self.assertEqual(state['last_full_attempt_at'], self.yesterday)
            self.assertEqual(state['local_collector']['collection_status'], 'unknown')
            self.assertFalse(p.waits_for_local_collector(state, self.later))

    def test_replay_rechecks_the_new_receipt_for_all_reader_and_rule_transitions(self):
        for field, different in (('build', dict(self.receipt['build'], tool_version='old')),
                                 ('collection_sha256', '0' * 64)):
            values = {'unknown': None, 'different': different, 'current': self.receipt[field]}
            for first in values:
                for second in values:
                    if first == second:
                        continue
                    with self.subTest(field=field, first=first, second=second):
                        cloud = self.root / (field + first + second)
                        incoming = {**self.receipt, field: values[first]}
                        state = self.send(cloud, incoming)
                        self.assertEqual(state['last_full_attempt_at'],
                                         NOW.isoformat() if first == 'current' else self.yesterday)
                        # Same bundle and bracket attempt, newer full-attempt clock on the replay.
                        incoming.update({field: values[second]}, checked_at=self.later.isoformat(),
                                        last_full_attempt_at=self.later.isoformat(), last_full_seconds=13)
                        replay = self.send(cloud, incoming, replay=True)
                        expected = ((self.later.isoformat(), 13) if second == 'current' else
                                    (NOW.isoformat(), 9) if first == 'current' else (self.yesterday, 31))
                        self.assertEqual((replay['last_full_attempt_at'], replay['last_full_seconds']), expected)
                        self.assertEqual(p.waits_for_local_collector(replay, self.later), second == 'current')

    def test_pause_flags_agree_with_manifest_for_damaged_absent_and_connected_collectors(self):
        with patch.dict(p.CONFIG, cloud_collection_paused_reason='synthetic pause'), \
             patch.object(p.base, 'fetch_official', return_value=official()), \
             patch.object(p.base, 'now_utc', return_value=NOW), patch.object(p.base, 'log'), \
             patch.object(p.base, 'collect_bundle') as collect:
            restored = build.report(None, build.identity(p.base.VERSION))
            for index, value in enumerate((None, ['connected'], 'bad', 1, False, {}, restored,
                                           {'status': 'disconnected'}, {'status': 'connected'})):
                with self.subTest(value=value):
                    folder = self.root / str(index)
                    state = {'attempts': {'gold': {'status': 'failed', 'at': NOW.isoformat(), 'errors': []}}}
                    if value is not None:
                        state['local_collector'] = value
                    p.write_json(folder / 'publication.json', state)
                    p.retain_success(bundle(), folder)
                    flags = {}
                    with patch.object(p, 'output_flag', side_effect=flags.__setitem__):
                        published = p.run(folder, folder / 'site')
                    connected = isinstance(value, dict) and value.get('status') == 'connected'
                    self.assertEqual(published['collection_paused_reason'], None if connected else 'synthetic pause')
                    self.assertEqual((flags['collection_paused'], flags['source_failed']), (not connected, connected))
            collect.assert_not_called()


class BuildWarnings(unittest.TestCase):
    @staticmethod
    def snapshot(reader='unknown', rules='matches-rules', hours=0, quiet=False):
        m = manifest(age=-hours, pred_age=-hours, collector_age=8 if quiet else -hours, published_at=iso(-hours))
        m['patch_check']['checked_at'] = iso(-hours)
        m['local_collector'].update(build_status=reader, collection_status=rules)
        return {'manifest': m, 'coverage_complete': True, 'observer_problems': []}

    def test_warning_is_nonblocking_and_independent_of_silence(self):
        for reader, rules, detail in ((None, None, 'unknown'), ('unknown', 'matches-rules', 'unknown'),
                                      ('different-source', 'matches-rules', 'different'),
                                      ('matches-source', None, 'unknown'), ('matches-source', 'different-rules', 'different')):
            for quiet in (False, True):
                with self.subTest(reader=reader, rules=rules, quiet=quiet):
                    m = self.snapshot(reader, rules, quiet=quiet)['manifest']
                    if reader is None:
                        m['local_collector'].pop('build_status')
                    problems = watchdog.check(m, {}, WATCH_NOW)
                    self.assertEqual(ids(problems), ['collector-build', 'collector-quiet'] if quiet else ['collector-build'])
                    warning = next(p for p in problems if p['id'] == 'collector-build')
                    self.assertFalse(warning['refresh'])
                    self.assertIn(detail, warning['summary'].lower())
                    self.assertIn('rules' if reader == 'matches-source' else 'reader', warning['summary'].lower())
                    self.assertFalse(watchdog.refresh_decision(m, problems, {}, WATCH_NOW)['dispatch'])
        self.assertEqual(ids(watchdog.check(manifest(local_collector=None), {}, WATCH_NOW)), ['collector-quiet'])

    def test_watchdog_grace_needs_matching_rules_even_for_current_readers(self):
        for rules in (None, 'unknown', 'different-rules', 'matches-rules'):
            with self.subTest(rules=rules):
                m = manifest(age=30)
                m['local_collector'].update(build=build.identity(m['app']['version']),
                                            collection_sha256=build.collection_identity())
                if rules is None:
                    m['local_collector'].pop('collection_status', None)
                else:
                    m['local_collector']['collection_status'] = rules
                problems = watchdog.check(m, {}, WATCH_NOW)
                state = {'open': {'stats-age': {'first_seen': iso(2)}}}
                decision = watchdog.refresh_decision(m, problems, state, WATCH_NOW)
                self.assertEqual(decision['dispatch'], rules != 'matches-rules')

    def test_watchdog_cannot_wait_on_a_stale_published_match_after_local_rules_or_readers_change(self):
        m = manifest(age=30)
        m['local_collector'].update(build=build.identity(m['app']['version']),
                                    collection_sha256=build.collection_identity())
        state = {'open': {'stats-age': {'first_seen': iso(2)}}}
        problems = watchdog.check(m, {}, WATCH_NOW)
        self.assertFalse(watchdog.refresh_decision(m, problems, state, WATCH_NOW)['dispatch'])
        for field, value in (('collection_sha256', None), ('collection_sha256', '0' * 64),
                             ('build', None), ('build', build.identity('different'))):
            with self.subTest(field=field), patch.dict(m['local_collector'], {field: value}):
                self.assertTrue(watchdog.refresh_decision(m, problems, state, WATCH_NOW)['dispatch'])

    def test_unavailable_evidence_never_closes_and_reopens_an_unchanged_build_warning(self):
        api = FakeIssues()
        state = {}
        decision = {'dispatch': False}
        for hour in range(6):
            now = WATCH_NOW + dt.timedelta(hours=hour)
            m = self.snapshot(hours=hour)['manifest']
            if hour == 2:
                m = None
            if hour == 4:
                m['local_collector'] = None
            problems = watchdog.check(m, {}, now)
            state = watchdog.next_state(state, problems, decision, now)
            watchdog.sync_issues(problems, state, decision, api, now)
        self.assertEqual(api.calls, [('create', 1)])
        self.assertEqual(state['open']['collector-build']['first_seen'], WATCH_NOW.isoformat())

    def test_one_watchdog_issue_no_heartbeat_edits_then_change_and_clear(self):
        api = FakeIssues()
        state = {}
        decision = {'dispatch': False}
        for hour, reader in enumerate(('unknown', 'unknown', 'unknown', 'different-source',
                                       'different-source', 'matches-source')):
            now = WATCH_NOW + dt.timedelta(hours=hour)
            m = self.snapshot(reader, hours=hour)['manifest']
            problems = watchdog.check(m, {}, now)
            state = watchdog.next_state(state, problems, decision, now)
            watchdog.sync_issues(problems, state, decision, api, now)
        self.assertEqual([call[:2] for call in api.calls], [('create', 1), ('update', 1), ('close', 1)])

    def test_owner_preview_only_warns_on_status_changes_even_after_a_day(self):
        state = {}
        for hour, reader, rules, expected in (
                (0, 'unknown', 'unknown', 'unknown'),
                (1, 'unknown', 'unknown', None),
                (25, 'unknown', 'unknown', None),
                (26, 'different-source', 'matches-rules', 'different'),
                (51, 'different-source', 'matches-rules', None),
                (52, 'matches-source', 'different-rules', 'rules'),
                (53, 'matches-source', 'matches-rules', None),
                (54, 'matches-source', 'different-rules', 'rules')):
            with self.subTest(hour=hour):
                snapshot = self.snapshot(reader, rules, hours=hour)
                notice, state = owner_alerts.plan(snapshot, state, WATCH_NOW + dt.timedelta(hours=hour))
                if expected:
                    self.assertFalse(notice['delivery_enabled'])
                    self.assertIn(expected, notice['body'].lower())
                    self.assertIn('collector', notice['body'].lower())
                else:
                    self.assertIsNone(notice)

    def test_unrelated_reminders_do_not_repeat_the_warning_or_restart_its_clock(self):
        notice, state = owner_alerts.plan(self.snapshot(quiet=True), {}, WATCH_NOW)
        self.assertIn('collector-quiet', notice['body'])
        self.assertIn('source-reader', notice['body'])
        incomplete = self.snapshot('matches-source', hours=2, quiet=True)
        incomplete['coverage_complete'] = False
        notice, state = owner_alerts.plan(incomplete, state, WATCH_NOW + dt.timedelta(hours=2))
        self.assertIsNone(notice)
        notice, state = owner_alerts.plan(self.snapshot(hours=25, quiet=True), state, WATCH_NOW + dt.timedelta(hours=25))
        self.assertIn('collector-quiet', notice['body'])
        self.assertNotIn('source-reader', notice['body'])
        self.assertIsNone(owner_alerts.plan(self.snapshot(hours=26, quiet=True), state,
                                             WATCH_NOW + dt.timedelta(hours=26))[0])
