"""PRED-M18: replay current and missing preceding articles using saved offline fixtures."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import predecessor_meta as m
import static_publish as publication
from test_static_independent_sources import partial

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/official-comparison-offline.json').read_text())
BASE = 'https://www.predecessorgame.com/en-US/news/patch-notes/Patch_Notes_'


class PatchComparison(unittest.TestCase):
    def fetch(self, html=None, older_missing=True, known=None, publisher=None):
        current, previous = FIXTURE['current'], FIXTURE['previous']
        index = ''.join('<a href="%s%s">%s</a>' % (BASE, v, v) for v in (current, previous))
        def get(url, **kw):
            if url == m.OFFICIAL_INDEX: return index, 200, 0.01
            if url == BASE + current:
                if html == '404': raise m.FetchError('HTTP 404')
                return html or FIXTURE['html'], 200, 0.01
            if older_missing: raise m.FetchError('HTTP 404')
            return FIXTURE['older_html'], 200, 0.01
        with tempfile.TemporaryDirectory() as temp, patch.object(m, 'DATA_DIR', Path(temp)), \
             patch.object(m, 'now_utc', return_value=publication.utc_time(FIXTURE['now'])), \
             patch.object(m, 'http_get', side_effect=get), patch.object(m.time, 'sleep'), \
             patch.object(m, 'previously_verified_patch', return_value=known), \
             patch.object(m, 'fetch_publisher_news', return_value=publisher or {'status': 'ok', 'entries': []}), \
             patch.object(m, 'guidance_packet_path', return_value=Path(temp) / 'no-packet.json'):
            return m.fetch_official()

    def test_missing_skipped_predecessor_does_not_erase_verified_current_hotfix(self):
        o = self.fetch()
        self.assertEqual((o['status'], o['live']['version']), ('verified', '1.20'))
        self.assertEqual(o['live']['hotfixes'][0]['version'], '1.20.1')
        self.assertEqual(o['comparison']['status'], 'unavailable')
        self.assertEqual(o['comparison']['version'], '1.18')
        self.assertEqual([a['version'] for a in o['articles']], ['1.20'])
        self.assertEqual(o['kept_articles'], [])
        self.assertEqual(publication.patch_summary(o)['version'], '1.20')
        self.assertEqual(publication.patch_summary(o)['comparison']['status'], 'unavailable')
        b = {'heroes': {}, 'items': {}, 'perks': {}}
        m.attach_official_changes(b, o)
        self.assertTrue(b['official_changes'])
        self.assertEqual({c['patch'] for c in b['official_changes']}, {'1.20'})

    def test_available_comparison_and_current_signature_still_work(self):
        o = self.fetch(older_missing=False)
        self.assertEqual(o['comparison']['status'], 'available')
        self.assertEqual(o['comparison']['version'], '1.18')
        self.assertIsNotNone(publication.live_signature(o))

    def test_publisher_hotfix_is_verified_by_current_article_without_comparison(self):
        publisher = {'status': 'ok', 'entries': [{'version': '1.20.1', 'status': 'published',
                     'official_links': [], 'title': 'Hotfix 1.20.1'}]}
        o = self.fetch(publisher=publisher)
        self.assertEqual(o['status'], 'verified')
        self.assertEqual(o['comparison']['status'], 'unavailable')

    def test_publication_entry_point_reports_current_check_separately(self):
        o = self.fetch()
        b = partial(); b['official'] = copy.deepcopy(o)
        saved = {k:getattr(m,k) for k in ('DATA_DIR','SNAP_DIR','LATEST_BUNDLE','SETTINGS_FILE','OUT_HTML')}
        try:
            with tempfile.TemporaryDirectory() as temp, patch.dict(publication.CONFIG, brackets=['gold']), \
                 patch.object(m, 'now_utc', return_value=publication.utc_time(FIXTURE['now'])), \
                 patch.object(m, 'fetch_official', return_value=o), patch.object(m, 'collect_bundle', return_value=b):
                manifest = publication.run(Path(temp), Path(temp) / 'site')
            self.assertEqual((manifest['patch_check']['status'], manifest['patch_check']['version']), ('verified','1.20'))
            self.assertEqual(manifest['patch_check']['comparison']['status'], 'unavailable')
        finally:
            for k,v in saved.items():setattr(m,k,v)

    def test_current_article_fetch_validation_and_known_patch_order_still_refuse(self):
        with self.assertRaises(m.FetchError): self.fetch(html='404')
        with self.assertRaisesRegex(ValueError, 'regressed'):
            self.fetch(known='1.21')
        publisher = {'status': 'ok', 'entries': [{'version': '1.20', 'status': 'published',
                     'official_links': [BASE + '1.20'], 'title': 'Update 1.20'}]}
        unverified = '<h1>V1.20 Patch Notes</h1><p>Release date not supplied.</p>'
        with self.assertRaisesRegex(ValueError, 'not verified'):
            self.fetch(html=unverified, older_missing=False, publisher=publisher)

    def test_missing_comparison_cannot_activate_comparison_dependent_guidance(self):
        o = self.fetch()
        packet = {'patch': '1.20', 'article_fingerprints': {'1.20': o['live']['fingerprint'], '1.18': 'old'},
                  'guidance': {}, 'reviewed_at': FIXTURE['now']}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'packet.json'; path.write_text(json.dumps(packet))
            with patch.object(m, 'guidance_packet_path', return_value=path), patch.object(m, 'validate_guidance_packet'):
                b = m.enrich_bundle({'heroes': {}, 'items': {}, 'perks': {}, 'errors': []}, o)
                m.enrich_bundle(b, o)
        self.assertEqual(b['guidance']['status'], 'needs review')
        self.assertEqual(b['corrections'], [])
        self.assertEqual(len([e for e in b['errors'] if e['source'] == 'Official patch comparison']), 1)
