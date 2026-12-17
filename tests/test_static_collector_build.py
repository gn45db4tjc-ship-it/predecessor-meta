"""PRED-M17: offline receipt → import → cloud publication, no owner-PC execution."""
import copy
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector_build as build
import import_local_feed as importer
import local_updater as updater
import static_publish as p
from test_static_publish import NOW, official
from test_static_independent_sources import partial


class CollectorBuild(unittest.TestCase):
    def test_identity_reads_named_source_only_and_changes_for_reader_fixes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in build.FILES:
                (root / name).write_text('synthetic source')
            first = build.identity('2.59.0', root)
            (root / 'private-key').write_text('never include')
            self.assertEqual(build.identity('2.59.0', root), first)
            (root / 'predecessor_meta.py').write_text('synthetic reader fix')
            self.assertNotEqual(build.identity('2.59.0', root), first)
            self.assertEqual(set(first), {'schema', 'tool_version', 'source_sha256'})

    def reader_digests(self, before, after):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in build.FILES:
                (root / name).write_bytes(b'synthetic source')
            reader = root / 'predecessor_meta.py'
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
                self.assertEqual(result['results']['gold'], 'no successful local bundle')
                self.assertIn('not a successful full collection', result['build_summary'])
                self.assertIsNone(p.read_json(root / 'cloud/publication.json').get('last_full_attempt_at'))

    def test_unknown_different_and_absent_pc_do_not_delay_cloud_entry_point(self):
        now = p.daily_boundary(NOW) + dt.timedelta(days=1, minutes=10)
        for value in (None, {'tool_version': 'old', 'schema': 1, 'source_sha256': '0' * 64}, 'absent'):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                state = {'last_full_attempt_at': (now - dt.timedelta(days=1)).isoformat(),
                         'last_attempted_signature': p.live_signature(official()), 'attempts': {}}
                if value != 'absent':
                    state['local_collector'] = {'checked_at': now.isoformat(), 'status': 'connected', 'build': value}
                p.write_json(root / 'publication.json', state)
                with patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}), patch.dict(p.CONFIG, brackets=['gold']), \
                     patch.object(p.base, 'now_utc', return_value=now), \
                     patch.object(p.base, 'fetch_official', return_value=official()), \
                     patch.object(p.base, 'collect_bundle', return_value=partial()) as collect:
                    manifest = p.run(root, root / 'site')
                collect.assert_called_once()
                self.assertEqual(manifest['cohorts']['gold']['status'], 'available')
                self.assertEqual(manifest['cohorts']['gold']['collector']['host'], 'cloud')
                self.assertNotEqual(manifest['cohorts']['gold']['source_dates']['pred_scoped']['status'], 'ok')
                if value != 'absent':
                    self.assertEqual(manifest['local_collector']['build_status'],
                                     'unknown' if value is None else 'different-source')
