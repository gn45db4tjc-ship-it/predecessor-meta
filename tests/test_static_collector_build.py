"""PRED-M17: offline receipt → import → cloud publication, no owner-PC execution."""
import copy
import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector_build as build
import import_local_feed as importer
import local_updater as updater
import package_source
import static_publish as p
from test_static_publish import NOW, bundle, official
from test_static_independent_sources import partial, previous

# Keep the expected reader set independent of the implementation under test.
READERS = ('predecessor_meta.py', 'patch_support.py', 'pred_api.py', 'pred_api_queries.json')


class CollectorBuild(unittest.TestCase):
    def test_identity_needs_only_readers_and_ignores_non_reader_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in READERS:
                (root / name).write_bytes(b'synthetic source')
            first = build.identity('2.59.0', root)
            self.assertIsNotNone(first)
            self.assertEqual(set(first), {'schema', 'tool_version', 'source_sha256'})
            for name in ('local_updater.py', 'static_publish.py', 'collector_build.py', 'private-key'):
                with self.subTest(name=name):
                    (root / name).write_bytes(b'not a reader')
                    self.assertEqual(build.identity('2.59.0', root), first)

    def test_source_package_includes_collector_build_and_all_its_inputs(self):
        self.assertIn('collector_build.py', package_source.FILES)
        self.assertEqual(set(build.FILES).difference(package_source.FILES), set())

    def reader_digests(self, before, after, name='predecessor_meta.py'):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for filename in build.FILES:
                (root / filename).write_bytes(b'synthetic source')
            reader = root / name
            reader.write_bytes(before)
            first = build.identity('2.59.0', root)['source_sha256']
            reader.write_bytes(after)
            return first, build.identity('2.59.0', root)['source_sha256']

    def test_reader_digest_ignores_checkout_line_endings(self):
        crlf, lf = self.reader_digests(b'def read():\r\n    return 1\r\n', b'def read():\n    return 1\n')
        self.assertEqual(crlf, lf)

    def test_reader_digest_changes_for_a_content_edit(self):
        before, after = self.reader_digests(b'def read():\n    return 1\n', b'def read():\n    return 2\n')
        self.assertNotEqual(before, after)

    def test_each_reader_input_changes_the_digest(self):
        for name in READERS:
            with self.subTest(name=name):
                before, after = self.reader_digests(b'original', b'changed', name)
                self.assertNotEqual(before, after)

    def test_validated_rejects_invalid_fields_even_with_the_right_keys(self):
        valid = {'schema': 1, 'tool_version': 'v1._-' * 8, 'source_sha256': '0123456789abcdef' * 4}
        self.assertEqual(build.validated(valid), valid)
        for field, values in (
                ('schema', (0, 2, '1', True, 1.0, None)),
                ('tool_version', (None, 42, '', 'x' * 41, 'v1 beta', 'v1/2', 'v1\n')),
                ('source_sha256', (None, 42, 'a' * 63, 'a' * 65, 'A' * 64, 'g' * 64, '0' * 64 + '\n'))):
            for value in values:
                with self.subTest(field=field, value=value):
                    bad = {**valid, field: value}
                    self.assertIsNone(build.validated(bad))
                    report = build.report(bad, valid)
                    self.assertEqual(report['build_status'], 'unknown')
                    self.assertIsNone(report['build'])

    def test_valid_build_with_extra_machine_field_is_rejected(self):
        current = build.identity(p.base.VERSION)
        extra = dict(current, machine='synthetic-private-id')
        self.assertIsNone(build.validated(extra))
        report = build.report(extra, current)
        self.assertEqual(report['build_status'], 'unknown')
        self.assertIsNone(report['build'])

    def test_only_a_matching_windows_build_can_advance_the_daily_clock(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(p.CONFIG, brackets=['gold']), \
             patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}):
            root = Path(temp)
            local, feed = root / 'local', root / 'feed'
            windows = dict(bundle(), collector={'host': 'windows'})
            p.retain_success(windows, local)
            p.write_json(local / 'publication.json', {
                'patch_check': p.patch_summary(official()), 'last_full_attempt_at': NOW.isoformat(),
                'last_full_seconds': 9, 'attempts': {'gold': {'status': 'ok', 'at': NOW.isoformat(), 'errors': []}}})
            receipt = updater.export_feed(local, feed)
            current = receipt['build']
            yesterday = (NOW - dt.timedelta(days=1)).isoformat()
            for name, value, expected, status in (
                    ('legacy', None, current, 'unknown'),
                    ('extra', dict(current, machine='synthetic-private-id'), current, 'unknown'),
                    ('old', dict(current, tool_version='old'), current, 'different-source'),
                    ('different', dict(current, source_sha256='0' * 64), current, 'different-source'),
                    ('unreadable', current, None, 'unknown'),
                    ('current', current, current, 'matches-source')):
                with self.subTest(name=name), patch.object(build, 'identity', return_value=expected):
                    cloud = root / name
                    incoming = dict(receipt, build=value)
                    if value is None:
                        incoming.pop('build')
                    p.write_json(feed / 'collector.json', incoming)
                    p.write_json(cloud / 'publication.json', {
                        'last_full_attempt_at': yesterday, 'last_full_seconds': 31,
                        'last_attempted_signature': p.live_signature(official()), 'attempts': {}})
                    matches = status == 'matches-source'
                    for outcome in ('imported', 'retained newer or identical bundle'):
                        with self.subTest(outcome=outcome):
                            result = importer.import_feed(feed, cloud)
                            self.assertEqual(result['results']['gold'], outcome)
                            self.assertEqual(result['build_status'], status)
                            saved = p.read_json(cloud / 'publication.json')
                            self.assertEqual(saved['attempts']['gold']['at'], NOW.isoformat())
                            stored = p.load_publication(cloud, 'gold')
                            self.assertEqual(stored['collector']['host'], 'windows')
                            self.assertEqual(stored['sources'], windows['sources'])
                            self.assertEqual(saved['last_full_attempt_at'], NOW.isoformat() if matches else yesterday)
                            self.assertEqual(saved['last_full_seconds'], 9 if matches else 31)
                            reason = p.collection_reason(saved, official(), NOW + dt.timedelta(minutes=10))
                            self.assertEqual(reason, None if matches else 'Daily update')
                    if name == 'extra':
                        p.render_site(cloud, cloud / 'site', saved)
                        for path in (cloud / 'publication.json', cloud / 'site/manifest.json'):
                            self.assertIsNone(p.read_json(path)['local_collector']['build'])
                            self.assertNotIn(b'synthetic-private-id', path.read_bytes())

    def test_unreadable_source_means_unknown_build_on_either_side(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in build.FILES:
                if name != 'patch_support.py':
                    (root / name).write_bytes(b'synthetic source')
            missing = build.identity(p.base.VERSION, root)
            self.assertIsNone(missing)
            current = build.identity(p.base.VERSION)
            self.assertIsNotNone(current)
            for received, expected in ((missing, current), (current, missing)):
                with self.subTest(received=received):
                    report = build.report(received, expected)
                    self.assertEqual(report['build_status'], 'unknown')
                    self.assertEqual(report['build'], received)
                    self.assertIn('source-reader fixes unverified', report['build_summary'])

    def test_non_dict_collector_cannot_delay_daily_cloud_collection(self):
        now = p.daily_boundary(NOW) + dt.timedelta(minutes=10)
        state = {'last_full_attempt_at': (now - dt.timedelta(days=1)).isoformat(),
                 'local_collector': ['connected']}
        with patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}):
            self.assertEqual(p.collection_reason(state, official(), now), 'Daily update')

    def test_render_site_reports_damaged_collector_as_unknown_without_inventing_a_check_in(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            p.retain_success(bundle(), root)
            for damaged in (['connected'], 'damaged', 42, False, [], None):
                with self.subTest(damaged=damaged), patch.dict(p.CONFIG, cloud_collection_paused_reason='paused'):
                    p.render_site(root, root / 'site', {'local_collector': damaged})
                    manifest = p.read_json(root / 'site/manifest.json')
                    self.assertEqual(manifest['collection_paused_reason'], 'paused')
                    collector = manifest['local_collector']
                    self.assertEqual(collector, build.report(None, build.identity(p.base.VERSION)))
                    self.assertEqual(collector['build_status'], 'unknown')
                    self.assertNotIn('checked_at', collector)
            p.render_site(root, root / 'site', {})
            self.assertIsNone(p.read_json(root / 'site/manifest.json')['local_collector'])

    def test_render_site_writes_a_build_summary_from_raw_collector_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            p.retain_success(bundle(), root)
            current = build.identity(p.base.VERSION)
            for value, status, detail in ((None, 'unknown', 'build unknown'),
                                          (current, 'matches-source', 'self-reported build matches current source')):
                with self.subTest(status=status):
                    state = {'local_collector': {'checked_at': NOW.isoformat(), 'build': value}}
                    p.render_site(root, root / 'site', state)
                    collector = p.read_json(root / 'site/manifest.json')['local_collector']
                    self.assertEqual(collector['build_status'], status)
                    self.assertIn(detail, collector['build_summary'])
                    self.assertIn('not a successful full collection', collector['build_summary'])

    def test_preview_cli_renders_a_different_reader_at_the_same_version(self):
        qa = p.ROOT / 'qa'
        qa.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=qa) as temp:
            root = Path(temp)
            seed = root / 'seed.json'
            p.write_json(seed, bundle())
            result = subprocess.run(
                [sys.executable, '-B', str(p.ROOT / 'tests/stage_preview.py'), '--collector', 'different',
                 '--seed', str(seed), '--output', str(root / 'site'), '--state-dir', str(root / 'state')],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = p.read_json(root / 'state/publication.json')['local_collector']
            self.assertNotIn('build_summary', receipt)
            self.assertEqual(receipt['build']['tool_version'], p.base.VERSION)
            self.assertNotEqual(receipt['build']['source_sha256'], build.identity(p.base.VERSION)['source_sha256'])
            collector = p.read_json(root / 'site/manifest.json')['local_collector']
            self.assertEqual(collector['build_status'], 'different-source')
            self.assertEqual(collector['collection_status'], 'matches-rules')
            self.assertIn('differs from current source', collector['build_summary'])
            self.assertIn('not a successful full collection', collector['build_summary'])

    def test_legacy_unknown_malformed_not_trusted_and_current_not_success(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); state = root / 'local'; feed = root / 'feed'
            p.write_json(state / 'publication.json', {'patch_check': p.patch_summary(official()),
                         'last_full_attempt_at': (NOW - dt.timedelta(days=2)).isoformat(),
                         'attempts': {'gold': {'status': 'failed', 'at': NOW.isoformat(), 'errors': []}}})
            receipt = updater.export_feed(state, feed)
            self.assertEqual(receipt['build'], build.identity(p.base.VERSION))
            for value, expected in ((None, 'unknown'), ({'machine': 'private'}, 'unknown'),
                                    (receipt['build'], 'matches-source')):
                current = copy.deepcopy(receipt)
                if value is None: current.pop('build')
                else: current['build'] = value
                p.write_json(feed / 'collector.json', current)
                result = importer.import_feed(feed, root / 'cloud')
                self.assertEqual(result['build_status'], expected)
                self.assertNotIn('last_full_attempt_at', result)
                self.assertEqual(result['results']['gold'], 'no successful local bundle')
                self.assertIn('not a successful full collection', result['build_summary'])
                self.assertIsNone(p.read_json(root / 'cloud/publication.json').get('last_full_attempt_at'))

    def test_unknown_different_and_absent_pc_do_not_delay_cloud_entry_point(self):
        now = p.daily_boundary(NOW) + dt.timedelta(days=1, minutes=10)
        different = {'tool_version': p.base.VERSION, 'schema': 1, 'source_sha256': '0' * 64}
        old_build = build.identity('old')
        for value, retain in ((None, False), (old_build, False), (different, False),
                              ('absent', False), (different, True)):
            with self.subTest(value=value, retain=retain), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                collected = partial()
                if retain:
                    old = previous()
                    old['collector'] = {'host': 'windows'}
                    with patch.object(p.base, 'apply_pred_game_data'):
                        self.assertTrue(p.base.retain_pred_partition(collected, old))
                state = {'last_full_attempt_at': (now - dt.timedelta(days=1)).isoformat(),
                         'last_attempted_signature': p.live_signature(official()), 'attempts': {}}
                if value != 'absent':
                    state['local_collector'] = {'checked_at': now.isoformat(), 'status': 'connected', 'build': value}
                p.write_json(root / 'publication.json', state)
                with patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}), patch.dict(p.CONFIG, brackets=['gold']), \
                     patch.object(p.base, 'now_utc', return_value=now), \
                     patch.object(p.base, 'fetch_official', return_value=official()), \
                     patch.object(p.base, 'collect_bundle', return_value=collected) as collect:
                    manifest = p.run(root, root / 'site')
                collect.assert_called_once()
                gold = manifest['cohorts']['gold']
                self.assertEqual(gold['status'], 'available')
                self.assertEqual(gold['collector']['host'], 'cloud')
                pred = gold['source_dates']['pred_scoped']
                if retain:
                    self.assertEqual(pred, {'status': 'retained', 'fetched_at': NOW.isoformat()})
                    self.assertEqual(gold['collector']['retained_from']['pred'], 'windows')
                else:
                    self.assertEqual(pred, {'status': 'failed', 'fetched_at': None})
                if value != 'absent':
                    self.assertEqual(manifest['local_collector']['build_status'],
                                     'unknown' if value is None else 'different-source')
