"""Corrupt cached state and partial live recovery (Codex audit #239 F4, F5; PRED-M11).

F4: a truncated publication.json in the restored Actions cache suppressed live recovery (its presence meant "state
exists"), then stopped the publisher when parsed, and was saved again under a key the next run restores. F5: after a
cache eviction, a restore that recovered Gold+ but rejected Silver+ copied the collection clock and wrote state, so the
next publish could replace the working site with Silver+ missing, and later runs never retried the restore.
"""
import copy
import datetime as dt
import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import import_local_feed as feed
import static_publish as sp

ROOT = Path(__file__).resolve().parents[1]
SITE = 'https://example.test/predecessor-meta/'
GOLD_AT = '2026-10-01T17:00:11-05:00'
SILVER_AT = '2026-10-01T16:40:02-05:00'


def seed():
    return json.loads(gzip.decompress((ROOT / 'public-seed-gold.json.gz').read_bytes()))


def bundles():
    gold = seed(); gold['generated_at'] = GOLD_AT
    silver = copy.deepcopy(gold); silver['generated_at'] = SILVER_AT
    silver['bracket'] = dict(silver['bracket'], segment='silver', label='Silver+', statz_ranked_field=['Silver'])
    return {'gold': gold, 'silver': silver}


def live_site(live, broken=()):
    """A fake live site serving each bundle under its checksum name; ranks in `broken` serve other bytes."""
    files, cohorts = {}, {}
    for rank, bundle in live.items():
        raw = json.dumps(bundle, ensure_ascii=False, separators=(',', ':')).encode('utf8')
        sha = hashlib.sha256(raw).hexdigest()
        url = 'bundles/%s-%s.json' % (rank, sha)
        files[SITE + url] = raw + b' ' if rank in broken else raw
        cohorts[rank] = {'url': url, 'sha256': sha, 'generated_at': bundle['generated_at'], 'status': 'available',
                         'source_signature': 'sig', 'last_attempt': {'status': 'ok', 'at': bundle['generated_at'], 'errors': []}}
    manifest = {'schema': 2, 'published_at': '2026-10-02T04:01:09+00:00', 'last_full_attempt_at': '2026-10-01T16:56:49-05:00',
                'patch_check': {'status': 'verified', 'version': '1.16.4', 'signature': 'sig'}, 'cohorts': cohorts}
    files[SITE + 'manifest.json'] = json.dumps(manifest).encode('utf8')
    return lambda u: files[u]


class SecondCacheLoss(unittest.TestCase):
    """Issue #284 (Codex verify of PR #241 at a52a9b1): once a hold ends the site goes out without the missing rank. The
    cache can be lost again after that, and the published manifest is then all that says the rank is missing."""
    START = sp.utc_time('2026-10-03T00:00:00+00:00')

    def setUp(self):
        self.live, self.dir, self.site = bundles(), Path(tempfile.mkdtemp()), None

    def at(self, hours):
        return mock.patch.object(sp.base, 'now_utc', return_value=self.START + dt.timedelta(hours=hours))

    def restore(self, hours, fetch=None, lost=False):
        """One restore pass at that hour, from `fetch` or from the site this test last published."""
        if lost:
            self.dir = Path(tempfile.mkdtemp())
        with self.at(hours):
            sp.restore_from_live(self.dir, SITE, fetch=fetch or (lambda url: self.site[url]))
            return (sp.load_state(self.dir) or {}).get('live_recovery')

    def publish(self, hours):
        out = Path(tempfile.mkdtemp())
        # The review replay and the page projection are the slow parts of a publication, and neither reads the record.
        with self.at(hours), mock.patch.object(sp, 'output_flag'), mock.patch.object(sp.base, 'review_saved_sources', side_effect=lambda b: b), \
                mock.patch.object(sp.projection, 'build', side_effect=ValueError('not under test')):
            manifest = json.loads(json.dumps(sp.render_site(self.dir, out, sp.load_state(self.dir))))
        if 'deploy_held' not in manifest:
            self.site = {SITE + str(p.relative_to(out)).replace('\\', '/'): p.read_bytes() for p in out.rglob('*.json')}
        return manifest

    @staticmethod
    def offline(url):
        raise OSError('offline')

    def expired(self, hours=25):
        """Silver+ fails its checksum, its hold ends and the site goes out without it."""
        self.restore(0, live_site(self.live, broken={'silver'}))
        self.assertEqual(self.publish(1)['deploy_held']['ranks'], ['silver'])
        manifest = self.publish(hours)
        self.assertEqual(manifest['recovery_expired']['ranks'], ['silver'])
        return manifest['recovery_expired']

    def test_the_published_record_survives_a_second_cache_loss(self):
        first = self.expired()
        self.assertEqual(first['pending'], {'silver': SILVER_AT})
        kept = self.restore(30, lost=True)
        self.assertEqual((kept['pending'], kept['since']), (first['pending'], first['since']))
        # The same gap is not held a second time, and it stays named.
        self.assertEqual(self.publish(30)['recovery_expired'], dict(first, reason=kept['reason']))
        # It ends when a bundle as new as the lost one is stored, and the published record ends with it.
        sp.retain_publication(self.live['silver'], self.dir)
        self.assertNotIn('recovery_expired', self.publish(31))
        self.assertIsNone(self.restore(32))
        self.assertIsNone(self.restore(33, lost=True))

    def test_an_older_bundle_standing_in_does_not_end_the_record_after_a_cache_loss(self):
        self.restore(0, live_site(self.live, broken={'silver'}))
        sp.retain_publication(dict(self.live['silver'], generated_at='2026-09-20T16:40:02-05:00'), self.dir)
        manifest = self.publish(25)
        self.assertEqual((manifest['recovery_expired']['ranks'], manifest['cohorts']['silver']['status']), (['silver'], 'available'))
        self.assertEqual(self.restore(30, lost=True)['pending'], {'silver': SILVER_AT})
        self.assertEqual(self.publish(30)['recovery_expired']['ranks'], ['silver'])

    def test_our_own_publication_does_not_answer_which_ranks_were_lost(self):
        self.restore(0, self.offline)
        sp.import_public_seed(ROOT / 'public-seed-gold.json.gz', self.dir)
        self.assertEqual(self.publish(1)['deploy_held']['ranks'], ['*'])
        self.assertEqual(self.publish(25)['recovery_expired']['ranks'], ['*'])
        for hours, lost in ((26, False), (27, True)):
            self.assertIn('*', self.restore(hours, lost=lost)['pending'])
            self.assertEqual(self.publish(hours)['recovery_expired']['ranks'], ['*'])
        # A manifest from before the unknown period does say it.
        self.dir = Path(tempfile.mkdtemp())
        self.restore(0, self.offline)
        self.assertIsNone(self.restore(1, live_site(self.live)))

    def test_a_rank_that_fails_later_gets_its_own_hold(self):
        self.expired()
        # Silver+'s hold is over. Gold+ is now lost as well: it is held for its own 24 hours.
        self.dir = Path(tempfile.mkdtemp())
        gold = SITE + json.loads(self.site[SITE + 'manifest.json'])['cohorts']['gold']['url']
        good, self.site[gold] = self.site[gold], b'{}'
        record = self.restore(30)
        self.assertEqual(sorted(record['pending']), ['gold', 'silver'])
        with self.at(31):
            state = sp.load_state(self.dir)
            self.assertEqual((sp.held_ranks(self.dir, state), sp.expired_hold(self.dir, state)['ranks']), (['gold'], ['silver']))
        with self.at(55):
            self.assertEqual(sp.held_ranks(self.dir, state), [])
            self.assertEqual(sp.expired_hold(self.dir, state)['ranks'], ['gold', 'silver'])
        self.site[gold] = good
        self.assertEqual(self.restore(32)['pending'], {'silver': SILVER_AT})

    def test_one_unreachable_pass_does_not_hide_a_known_rank(self):
        first = self.expired()
        self.assertEqual(self.restore(26, self.offline)['pending'], {'silver': SILVER_AT})
        self.assertEqual(self.publish(26)['recovery_expired']['ranks'], ['silver'])
        # With the state lost too, which ranks are missing is unknown: held again, until the manifest names them.
        self.assertEqual(self.restore(30, self.offline, lost=True)['pending'], {'*': None})
        self.assertEqual(self.publish(30)['deploy_held']['ranks'], ['*'])
        kept = self.restore(31)
        self.assertEqual((kept['pending'], kept['since']), (first['pending'], first['since']))
        self.assertEqual(self.publish(31)['recovery_expired']['ranks'], ['silver'])

    def test_a_published_record_of_the_wrong_shape_is_an_unknown_gap(self):
        self.expired()
        good = json.loads(self.site[SITE + 'manifest.json'])
        for record in (None, [], 'x', {}, {'ranks': None}, {'ranks': [[]]}, {'ranks': ['bogus']}, {'ranks': []}):
            with self.subTest(record=record):
                self.site[SITE + 'manifest.json'] = json.dumps(dict(good, recovery_expired=record)).encode()
                kept = self.restore(30, lost=True)
                self.assertEqual(kept['pending'], {'*': None})
                with self.at(31):
                    self.assertEqual(sp.held_ranks(self.dir, sp.load_state(self.dir)), ['*'])
        # Unusable parts of a record that names its rank: a missing date needs a bundle as new as the hold.
        for change, date in (({'pending': None}, None), ({'pending': {'silver': '2099-01-01T00:00:00Z'}}, None),
                               ({'started': [], 'since': 'x'}, SILVER_AT)):
            with self.subTest(change=change):
                record = dict(good['recovery_expired'], **change)
                self.site[SITE + 'manifest.json'] = json.dumps(dict(good, recovery_expired=record)).encode()
                self.assertEqual(self.restore(30, lost=True)['pending'], {'silver': date})

    def damaged(self, hours, lost=True, **change):
        """A pass over the last publication with parts of its record changed (None removes a part)."""
        good = json.loads(self.site[SITE + 'manifest.json'])
        record = {k: v for k, v in dict(good['recovery_expired'], **change).items() if v is not None}
        return self.restore(hours, lambda url: json.dumps(dict(good, recovery_expired=record)).encode() if url.endswith('manifest.json') else self.site[url], lost=lost)

    def held(self, hours):
        with self.at(hours):
            state = sp.load_state(self.dir)
            return sp.held_ranks(self.dir, state), sp.expired_hold(self.dir, state).get('ranks', [])

    def two_gaps(self):
        """Silver+ and Diamond+ are both missing, with different starts, and the site went out without them."""
        self.live['diamond'] = copy.deepcopy(self.live['silver'])
        self.live['diamond']['bracket'].update(segment='diamond', label='Diamond+', statz_ranked_field=['Diamond'])
        self.restore(0, live_site(self.live, broken={'silver', 'diamond'}))
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        state['live_recovery']['started']['diamond'] = sp.base.iso(self.START + dt.timedelta(hours=10))
        path.write_text(json.dumps(state), encoding='utf8')
        self.assertEqual(self.held(30), (['diamond'], ['silver']))
        record = self.publish(40)['recovery_expired']
        self.assertEqual(record['ranks'], ['diamond', 'silver'])
        return state, record

    # Codex's check of PR #298 at cfe6a39, and Muse's notes on the same lines.
    def test_a_rank_without_its_own_start_never_takes_another_ranks(self):
        state, record = self.two_gaps()
        # In the saved state: Diamond+ is held although `since`, Silver+'s start, is more than 24 hours old.
        for started in ({'silver': state['live_recovery']['started']['silver']}, {'silver': state['live_recovery']['started']['silver'], 'diamond': 'x'}):
            changed = copy.deepcopy(state)
            changed['live_recovery']['started'] = started
            (self.dir / 'publication.json').write_text(json.dumps(changed), encoding='utf8')
            self.assertEqual(self.held(30), (['diamond'], ['silver']))
        # In the published record, after the state was lost: its hold begins again, and ends.
        kept = self.damaged(50, started={'silver': record['started']['silver']})
        self.assertEqual(kept['started'], {'silver': record['started']['silver'], 'diamond': sp.base.iso(self.START + dt.timedelta(hours=50))})
        self.assertEqual((self.held(51), self.held(75)), ((['diamond'], ['silver']), ([], ['diamond', 'silver'])))

    def test_a_lost_date_never_lets_an_older_bundle_replace_the_rank(self):
        first = self.expired()
        older = dict(self.live['silver'], generated_at='2026-09-20T16:40:02-05:00')
        for change in ({'pending': {'silver': 'x'}}, {'pending': {'silver': None}}, {'pending': {}}, {'pending': []}, {'pending': None},
                       {'pending': {'silver': 'x'}, 'started': {}}, {'pending': {'silver': 'x'}, 'started': None, 'since': 'x'}):
            with self.subTest(change=change):
                self.dir = Path(tempfile.mkdtemp())
                sp.retain_publication(older, self.dir)
                kept = self.damaged(30, lost=False, **change)
                self.assertEqual(list(kept['pending']), ['silver'])
                self.damaged(31, lost=False, **change)
                self.assertIn('silver', sum(self.held(32), []))
                # A bundle collected after the hold began replaces it.
                sp.retain_publication(dict(older, generated_at=sp.base.iso(self.START + dt.timedelta(hours=33))), self.dir)
                self.assertEqual(self.held(34), ([], []))
        # The same in the saved state. The live site from before the loss still says the date.
        self.dir = Path(tempfile.mkdtemp())
        self.restore(0, live_site(self.live, broken={'silver'}))
        sp.retain_publication(older, self.dir)
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        state['live_recovery']['pending'] = {'silver': None}
        path.write_text(json.dumps(state), encoding='utf8')
        self.assertEqual((self.held(1), self.held(25)), ((['silver'], []), ([], ['silver'])))
        self.assertEqual(self.restore(2, self.offline)['pending'], {'silver': None})
        self.assertEqual(self.restore(3, live_site(self.live, broken={'silver'}))['pending'], {'silver': SILVER_AT})
        self.assertIsNone(self.restore(4, live_site(self.live)))
        self.assertEqual(first['pending'], {'silver': SILVER_AT})

    def test_an_unusable_name_beside_a_usable_one_is_still_an_unknown_gap(self):
        first = self.expired()
        dates, started = first['pending'], first['started']
        for change in ({'ranks': ['silver', 'bogus']}, {'ranks': [None, 'silver']}, {'ranks': ['silver', ['gold']]}, {'ranks': None}, {'ranks': 'silver'},
                       {'pending': dict(dates, bogus=SILVER_AT)}, {'started': dict(started, bogus=first['since'])}):
            with self.subTest(change=change):
                kept = self.damaged(30, **change)
                self.assertEqual(kept['pending'], {'silver': SILVER_AT, '*': None})
                self.assertEqual(self.held(31), (['*'], ['silver']))
                self.assertEqual(self.publish(31)['deploy_held']['ranks'], ['*'])
        # A rank that only one part of the record names is missing too.
        for change in ({'pending': dict(dates, diamond=SILVER_AT)}, {'started': dict(started, diamond=first['since'])}, {'ranks': ['diamond', 'silver']}):
            with self.subTest(change=change):
                self.assertEqual(sorted(self.damaged(30, **change)['pending']), ['diamond', 'silver'])
        # The saved state: a start for a rank that is not pending says that a pending rank was lost.
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        state['live_recovery'].update(pending=dates, started=dict(started, gold=first['since']))
        path.write_text(json.dumps(state), encoding='utf8')
        with self.at(31):
            self.assertEqual(sp.load_state(self.dir)['live_recovery']['pending'], {'silver': SILVER_AT, '*': None})

    def test_an_unknown_gap_beside_a_known_one_is_published_and_kept(self):
        self.expired()
        self.damaged(30, ranks=['silver', 'bogus'])
        self.assertEqual(self.publish(55)['recovery_expired']['ranks'], ['*', 'silver'])
        kept = self.restore(56, lost=True)
        self.assertEqual(sorted(kept['pending']), ['*', 'silver'])

    def test_a_live_manifest_without_a_readable_date_does_not_answer_which_ranks_were_lost(self):
        for damage in ('x', None, '2099-01-01T00:00:00Z'):
            self.dir = Path(tempfile.mkdtemp())
            self.restore(0, self.offline)
            site = live_site(self.live)
            manifest = dict(json.loads(site(SITE + 'manifest.json')), published_at=damage)
            self.assertIn('*', self.restore(1, lambda url: json.dumps(manifest).encode() if url.endswith('manifest.json') else site(url))['pending'])

    def test_a_rank_without_a_start_gets_one_while_the_site_is_away(self):
        self.restore(0, live_site(self.live, broken={'silver'}))
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        state['live_recovery']['started'] = {'silver': None}
        path.write_text(json.dumps(state), encoding='utf8')
        kept = self.restore(1, self.offline)
        self.assertEqual((kept['pending'], kept['started']), ({'silver': SILVER_AT}, {'silver': sp.base.iso(self.START + dt.timedelta(hours=1))}))
        self.assertEqual((self.held(24), self.held(26)), ((['silver'], []), ([], ['silver'])))
        # The same with nothing but the record left: it holds no '*', so it names every rank that is missing.
        path.write_text(json.dumps({'schema': 1, 'attempts': {}, 'live_recovery': kept}), encoding='utf8')
        self.assertEqual(self.restore(2, self.offline)['pending'], {'silver': SILVER_AT})

    # Codex's precheck of PR #298 at e14da7c (A1, A2, D3).
    def test_a_date_that_is_not_known_is_never_guessed_so_the_exact_bundle_ends_the_gap(self):
        first = self.expired()
        # main published the record without dates or starts of its own; a damaged date is unknown in the same way.
        for change in ({'pending': None, 'started': None}, {'pending': {'silver': None}}, {'pending': {'silver': 'x'}}):
            with self.subTest(change=change):
                for hours, lost in ((30, True), (31, False)):
                    kept = self.damaged(hours, lost=lost, **change)
                    self.assertEqual((kept['pending'], kept['started']), ({'silver': None}, first['started']))
                saved = self.site
                published = self.publish(32)['recovery_expired']   # and it goes on being unknown through a publication
                self.assertEqual((published['ranks'], published['pending']), (['silver'], {'silver': None}))
                self.assertEqual(self.restore(33, lost=True)['pending'], {'silver': None})
                self.assertIsNone(self.restore(34, live_site(self.live)), 'the site from before the loss lists the exact bundle')
                self.assertNotIn('recovery_expired', self.publish(35))
                self.assertIsNone(self.restore(36, lost=True))
                self.site = saved
        # The same in the saved state, with a pass that finds no site and one that finds a site without the rank.
        self.dir = Path(tempfile.mkdtemp())
        self.restore(0, live_site(self.live, broken={'silver'}))
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        state['live_recovery']['pending'] = {'silver': None}
        path.write_text(json.dumps(state), encoding='utf8')
        self.restore(1, self.offline)
        self.assertEqual(self.restore(2, live_site({'gold': self.live['gold']}))['pending'], {'silver': None})
        self.assertIsNone(self.restore(3, live_site(self.live)))

    def test_a_first_pass_that_read_every_name_is_not_held_again_when_the_site_goes_away(self):
        # The manifest was read, no bundle passed, and the run stopped before anything else was saved.
        record = self.restore(0, live_site(self.live, broken={'gold', 'silver'}))
        self.assertEqual(sorted(record['pending']), ['gold', 'silver'])
        kept = self.restore(25, self.offline)
        self.assertEqual((kept['pending'], kept['started']), (record['pending'], record['started']))
        self.assertEqual(self.held(26), ([], ['gold', 'silver']))
        sp.retain_publication(self.live['gold'], self.dir)
        self.assertEqual(self.publish(26)['recovery_expired']['ranks'], ['silver'])
        # A pass that never read a manifest cannot say which ranks there were, and the next one doesn't either.
        self.assertIn('*', self.restore(27, self.offline, lost=True)['pending'])
        self.assertIn('*', self.restore(28, self.offline)['pending'])

    def saved_by_main(self, pending, hours=0):
        """The saved record as the publisher before Issue #284 (538e316) wrote it: one start, `since`, for every rank."""
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        del state['live_recovery']['started']
        state['live_recovery'].update(pending=pending, since=sp.base.iso(self.START + dt.timedelta(hours=hours)))
        path.write_text(json.dumps(state), encoding='utf8')

    # Codex's second and third precheck of PR #298: two records main saved, each followed by an update and an outage.
    def test_an_outage_after_an_update_begins_no_second_hold(self):
        record = self.restore(0, live_site(self.live, broken={'gold', 'silver'}))
        self.saved_by_main(record['pending'])
        kept = self.restore(25, self.offline)
        self.assertEqual((kept['pending'], set(kept['started'].values())), (dict(record['pending'], **{'*': None}), {record['since']}))
        sp.retain_publication(self.live['gold'], self.dir)
        manifest = self.publish(26)
        self.assertNotIn('deploy_held', manifest)
        self.assertEqual(manifest['recovery_expired']['ranks'], ['*', 'silver'])
        # The site from before the loss says which ranks there were: only the one still missing stays.
        self.assertEqual(self.restore(27, live_site(self.live, broken={'silver'}))['pending'], {'silver': SILVER_AT})

    def test_an_outage_after_an_update_holds_a_gap_that_only_the_site_names(self):
        self.expired()
        # The state is lost again and Gold+ fails too. main saved Gold+ alone; the site still names Silver+.
        site, gold = self.site, SITE + json.loads(self.site[SITE + 'manifest.json'])['cohorts']['gold']['url']
        self.site = dict(site, **{gold: b'{}'})
        gold_at = self.restore(30, lost=True)['pending']['gold']
        self.saved_by_main({'gold': gold_at}, 30)
        self.site = site
        kept = self.restore(31, self.offline)
        self.assertEqual(kept['started']['*'], kept['since'])
        self.assertEqual(kept['since'], sp.base.iso(self.START + dt.timedelta(hours=30)))
        sp.retain_publication(self.live['gold'], self.dir)
        self.assertEqual(self.publish(31)['deploy_held']['ranks'], ['*'])
        # The hold still ends, with an alert; and once the site answers, it names Silver+ again.
        self.assertEqual(self.held(55), ([], ['*']))
        self.assertEqual(self.restore(32)['pending'], {'silver': SILVER_AT})
        self.assertEqual(self.publish(32)['recovery_expired']['ranks'], ['silver'])

    def test_a_record_saved_before_each_rank_had_its_own_start_keeps_its_clock(self):
        self.restore(0, live_site(self.live, broken={'silver'}))
        self.saved_by_main({'silver': SILVER_AT})
        self.restore(20, live_site(self.live, broken={'silver'}))
        self.assertEqual(self.publish(25)['recovery_expired']['ranks'], ['silver'])

    def test_a_start_that_is_no_past_time_holds_its_rank(self):
        self.restore(0, live_site(self.live, broken={'silver'}))
        path = self.dir / 'publication.json'
        state = json.loads(path.read_text(encoding='utf8'))
        for started in ({'silver': 'x'}, {'silver': 5}, {'silver': '2099-01-01T00:00:00Z'}, {'silver': None}, [], 'x'):
            with self.subTest(started=started), self.at(30):
                changed = copy.deepcopy(state)
                changed['live_recovery']['started'] = started
                path.write_text(json.dumps(changed), encoding='utf8')
                loaded = sp.load_state(self.dir)
                self.assertEqual((loaded['attempts'], loaded['live_recovery']['pending']), (state['attempts'], {'silver': SILVER_AT}))
                self.assertEqual(sp.held_ranks(self.dir, loaded), ['silver'])
                sp.save_state(self.dir, loaded)


class CorruptState(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def write(self, text):
        (self.dir / 'publication.json').write_text(text, encoding='utf8')

    def test_truncated_state_is_set_aside_and_recovered_from_the_live_site(self):
        self.write('{"schema": 1, "attempts": {"gold": {"status": "ok"')
        report = sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))
        self.assertEqual(report['restored'], ['gold', 'silver'])
        state = sp.load_state(self.dir)
        self.assertEqual(state['last_full_attempt_at'], '2026-10-01T16:56:49-05:00')
        self.assertEqual(sp.load_publication(self.dir, 'silver')['generated_at'], SILVER_AT)
        self.assertNotIn('live_recovery', state)
        self.assertEqual(len(list(self.dir.glob('publication.json.invalid-*'))), 1)

    def test_a_failed_restore_after_truncation_leaves_the_next_run_eligible(self):
        self.write('{"schema": 1, "atte')
        def offline(url):
            raise OSError('offline')
        sp.restore_from_live(self.dir, SITE, fetch=offline)
        self.assertEqual(list(sp.load_state(self.dir)['live_recovery']['pending']), ['*'])
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))['restored'], ['gold', 'silver'])
        self.assertNotIn('live_recovery', sp.load_state(self.dir))
        self.assertEqual(sp.load_publication(self.dir, 'gold')['generated_at'], GOLD_AT)

    def test_wrong_shapes_are_set_aside(self):
        for text in ('[1]', '{"attempts": [1]}', '{"attempts": {"gold": 3}}', '{"required_retry": "x"}',
                     '{"last_full_attempt_at": 5}'):
            self.write(text)
            self.assertIsNone(sp.load_state(self.dir), text)
            self.assertFalse((self.dir / 'publication.json').exists(), text)

    def test_a_null_object_field_is_set_aside_and_recovered(self):
        # Codex verify of PR #241 (item c): "attempts": null passed validation, skipped the restore, then crashed the
        # manifest step on state.get('attempts', {}).get(...).
        for key in sp.STATE_OBJECTS:
            if key == 'live_recovery':
                continue
            self.write(json.dumps({'schema': 1, 'attempts': {}, key: None}))
            self.assertIsNone(sp.load_state(self.dir), key)
            self.assertFalse((self.dir / 'publication.json').exists(), key)
        # A null recovery record is repaired instead (VERIFY-4 d): its ranks are unknown, so everything is held
        # until the next pass reads the live manifest.
        self.write(json.dumps({'schema': 1, 'attempts': {}, 'live_recovery': None}))
        self.assertEqual(sp.load_state(self.dir)['live_recovery']['pending'], {'*': None})
        self.write('{"schema": 1, "attempts": null}')
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))['restored'], ['gold', 'silver'])
        self.assertIsInstance(sp.load_state(self.dir)['attempts'], dict)

    def test_an_incomplete_or_nested_wrong_state_is_set_aside(self):
        # Muse review of PR #241: {} and wrong nested fields passed, then run() failed on state['attempts'][bracket]
        # or on int() of a nested count, every hourly run.
        for state in ({}, {'schema': 1},
                      {'attempts': {'gold': {'errors': 'x'}}}, {'attempts': {'gold': {'errors': [3]}}},
                      {'attempts': {'gold': {'status': 5}}}, {'attempts': {'gold': {'seconds': 'slow'}}},
                      {'attempts': {}, 'required_retry': {'attempts': '2'}}, {'attempts': {}, 'required_retry': {'attempts': True}},
                      {'attempts': {}, 'required_retry': {'next_at': 'soon'}}, {'attempts': {}, 'pred_retry': {'attempts': -1}},
                      {'attempts': {}, 'pred_retry': {'limit': 'four'}}, {'attempts': {}, 'patch_check': {'signature': 7}},
                      # Muse round 2: the watchdog int()s required_retry.limit, and the retry rules match each error's
                      # source and detail as text.
                      {'attempts': {}, 'required_retry': {'limit': 'two'}}, {'attempts': {}, 'required_retry': {'limit': -1}},
                      {'attempts': {'gold': {'errors': [{'source': 5}]}}}, {'attempts': {'gold': {'errors': [{'detail': ['HTTP 403']}]}}},
                      {'attempts': {'gold': {'errors': [{'severity': {'x': 1}}]}}}):
            self.write(json.dumps(state))
            self.assertIsNone(sp.load_state(self.dir), state)
            self.assertFalse((self.dir / 'publication.json').exists(), state)
        self.write('{}')
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))['restored'], ['gold', 'silver'])
        self.assertIsInstance(sp.load_state(self.dir)['attempts'], dict)

    def test_states_the_publisher_writes_are_kept(self):
        for state in ({'schema': 1, 'attempts': {}},
                      {'schema': 1, 'attempts': {'gold': {'at': '2026-11-28T00:00:00+00:00', 'status': 'interrupted', 'reason': 'daily',
                                                          'errors': [{'source': 'Daily collection', 'severity': 'error', 'detail': 'x'},
                                                                     {'source': 'Pred.gg', 'severity': 'error', 'detail': None}]}},
                       'required_retry': {'pending': False, 'blocked': False, 'attempts': 0, 'limit': 2, 'next_at': None, 'reason': None},
                       'pred_retry': {'pending': True, 'attempts': 1, 'limit': 4, 'next_at': '2026-11-28T02:30:00+00:00'},
                       'patch_check': {'status': 'verified', 'signature': None, 'version': '1.18'},
                       'live_recovery': {'pending': {'silver': SILVER_AT}, 'since': '2026-11-28T00:00:00+00:00', 'checked_at': '2026-11-28T00:00:00+00:00', 'reason': 'x'}}):
            self.write(json.dumps(state))
            self.assertEqual(sp.load_state(self.dir), state)

    def test_a_null_retry_count_is_kept_and_read_as_zero(self):
        # Muse round 3: nested_problem allows a null count, and collection_reason then failed on int(None).
        state = {'schema': 1, 'attempts': {}, 'last_full_attempt_at': '2026-11-28T00:00:00+00:00',
                 'required_retry': {'pending': True, 'blocked': False, 'attempts': None},
                 'pred_retry': {'pending': True, 'attempts': None}}
        self.write(json.dumps(state))
        self.assertEqual(sp.load_state(self.dir), state)
        now = dt.datetime(2026, 11, 28, 6, tzinfo=dt.timezone.utc)
        with mock.patch.object(sp, 'daily_boundary', return_value=now - dt.timedelta(hours=7)):
            self.assertEqual(sp.collection_reason(state, {}, now), 'Automatic required-source retry')

    def test_an_error_without_a_source_or_detail_is_read_as_empty_text(self):
        # Muse round 2: a kept state may carry an error whose source or detail is null; the retry rules read it as ''.
        attempt = {'status': 'partial', 'errors': [{'source': None, 'severity': 'error', 'detail': None}]}
        self.assertFalse(sp.required_source_block(attempt))
        self.assertFalse(sp.pred_retryable(attempt))
        self.assertTrue(sp.required_source_failure(attempt))
        self.assertFalse(sp.optional_pred_only(attempt, None))

    def test_valid_state_is_kept_and_restore_leaves_it_alone(self):
        self.write('{"schema": 1, "attempts": {}, "marker": 1}')
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(bundles()))['restored'], [])
        self.assertEqual(sp.load_state(self.dir)['marker'], 1)

    def test_the_windows_importer_does_not_crash_on_truncated_state(self):
        self.write('{"schema": 1, "att')
        folder = Path(tempfile.mkdtemp())
        (folder / 'collector.json').write_text('{"schema": 1, "bundles": []}', encoding='utf8')
        self.assertEqual(feed.import_feed(folder, self.dir)['status'], 'rejected')


class PartialRecovery(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.live = bundles()

    def test_a_rejected_rank_holds_deployment_and_is_restored_on_replay(self):
        report = sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        self.assertEqual((report['restored'], sorted(report['rejected'])), (['gold'], ['silver']))
        state = sp.load_state(self.dir)
        self.assertEqual(state['live_recovery']['pending'], {'silver': SILVER_AT})
        self.assertEqual(sp.held_ranks(self.dir, state), ['silver'])
        # Replay with valid Silver+ bytes: both ranks are present with their original dates, nothing is held.
        self.assertEqual(sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live))['restored'], ['silver'])
        state = sp.load_state(self.dir)
        self.assertNotIn('live_recovery', state)
        self.assertEqual(sp.held_ranks(self.dir, state), [])
        self.assertEqual({r: sp.load_publication(self.dir, r)['generated_at'] for r in ('gold', 'silver')},
                         {'gold': GOLD_AT, 'silver': SILVER_AT})

    def test_an_older_seed_is_not_a_replacement_for_a_newer_live_rank(self):
        sp.restore_from_live(self.dir, SITE, fetch=live_site({'gold': self.live['gold']}, broken={'gold'}))
        sp.import_public_seed(ROOT / 'public-seed-gold.json.gz', self.dir)
        self.assertIsNotNone(sp.load_publication(self.dir, 'gold'))
        self.assertEqual(sp.held_ranks(self.dir, sp.load_state(self.dir)), ['gold'])

    def test_the_hold_ends_after_its_window(self):
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        state = sp.load_state(self.dir)
        later = sp.utc_time(state['live_recovery']['since']) + dt.timedelta(hours=25)
        self.assertEqual(sp.held_ranks(self.dir, state, now=later), [])

    def test_an_expired_hold_publishes_and_names_the_missing_rank(self):
        # Will's decision of 28 Nov 2026 on PR #241: keep the 24-hour limit, and alert. After the hold the site is
        # published, and the manifest names the rank still missing so the watchdog opens an issue.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        state = sp.load_state(self.dir)
        since = sp.utc_time(state['live_recovery']['since'])
        self.assertEqual(sp.expired_hold(self.dir, state, now=since + dt.timedelta(hours=23)), {})
        expired = sp.expired_hold(self.dir, state, now=since + dt.timedelta(hours=25))
        self.assertEqual((expired['ranks'], expired['hold_hours'], expired['since']), (['silver'], 24, state['live_recovery']['since']))
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(sp.base, 'now_utc', return_value=since + dt.timedelta(hours=25)), mock.patch.object(sp, 'output_flag') as flag:
            manifest = sp.render_site(self.dir, out, state)
        self.assertNotIn('deploy_held', manifest)
        self.assertEqual(manifest['recovery_expired']['ranks'], ['silver'])
        flag.assert_any_call('publishable', True)
        self.assertEqual(json.loads((out / 'manifest.json').read_text(encoding='utf8'))['recovery_expired']['ranks'], ['silver'])
        # Codex review of #241 at 7c5dc11: the next pass reads a live site that now lists Silver as unavailable; Silver
        # stays pending with its original date and start, so the alert stays until a bundle replaces it.
        first = copy.deepcopy(state['live_recovery'])
        sp.restore_from_live(self.dir, SITE, fetch=live_site({'gold': self.live['gold']}))
        kept = sp.load_state(self.dir)['live_recovery']
        self.assertEqual((kept['pending'], kept['since']), (first['pending'], first['since']))
        self.assertEqual(sp.expired_hold(self.dir, sp.load_state(self.dir), now=since + dt.timedelta(hours=26))['ranks'], ['silver'])
        # Without a readable start time the hold lasts, so nothing has expired.
        self.assertEqual(sp.expired_hold(self.dir, {'live_recovery': {'pending': {'silver': SILVER_AT}}}), {})

    def test_an_expired_hold_on_an_unreadable_live_manifest_names_the_manifest(self):
        # Muse round 5 on PR #241: the '*' case (the live manifest itself could not be read) had no expiry test.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        state = sp.load_state(self.dir)
        state['live_recovery'].update(pending={'*': None}, started={'*': state['live_recovery']['since']})
        since = sp.utc_time(state['live_recovery']['since'])
        self.assertEqual(sp.held_ranks(self.dir, state), ['*'])
        self.assertEqual(sp.expired_hold(self.dir, state, now=since + dt.timedelta(hours=23)), {})
        self.assertEqual(sp.expired_hold(self.dir, state, now=since + dt.timedelta(hours=25))['ranks'], ['*'])
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(sp.base, 'now_utc', return_value=since + dt.timedelta(hours=25)), \
                mock.patch.object(sp, 'output_flag') as flag, mock.patch('builtins.print') as said:
            manifest = sp.render_site(self.dir, out, state)
        self.assertNotIn('deploy_held', manifest)
        self.assertEqual(manifest['recovery_expired']['ranks'], ['*'])
        flag.assert_any_call('publishable', True)
        self.assertTrue(any('the live manifest' in str(c) for c in said.call_args_list), said.call_args_list)

    def test_an_unreadable_live_manifest_stops_mattering_once_every_rank_is_collected_again(self):
        # Muse review of PR #241 at 3c4d452: '*' held deployment, then alerted, although a full collection had replaced
        # every rank. An older or partial set still holds.
        state = {'schema': 1, 'attempts': {}, 'live_recovery': {'pending': {'*': None}, 'since': '2026-10-02T00:00:00+00:00'}}
        now = sp.utc_time('2026-10-02T06:00:00+00:00')
        stored = {r: {'generated_at': '2026-10-02T05:00:00+00:00'} for r in sp.CONFIG['brackets']}
        with mock.patch.object(sp, 'load_publication', side_effect=lambda folder, rank: stored[rank]):
            self.assertEqual(sp.held_ranks(self.dir, state, now=now), [])
            self.assertEqual(sp.expired_hold(self.dir, state, now=now + dt.timedelta(hours=25)), {})
            for other in (None, {'generated_at': '2026-10-01T23:00:00+00:00'}):
                stored['silver'] = other
                self.assertEqual(sp.held_ranks(self.dir, state, now=now), ['*'])
                self.assertEqual(sp.expired_hold(self.dir, state, now=now + dt.timedelta(hours=25))['ranks'], ['*'])

    def test_a_null_pending_map_is_repaired_and_the_live_site_read_again(self):
        # Codex verify of PR #241 (VERIFY-7 c): null passed the state check and read as "nothing pending".
        for record in ({'pending': None}, {}, {'pending': {}}, {'pending': {'bogus': SILVER_AT}}):
            with self.subTest(record=record):
                folder = Path(tempfile.mkdtemp())
                (folder / 'publication.json').write_text(json.dumps({'schema': 1, 'attempts': {}, 'live_recovery': record}), encoding='utf8')
                self.assertEqual(sp.held_ranks(folder, sp.load_state(folder)), ['*'])
                self.assertEqual(sp.restore_from_live(folder, SITE, fetch=live_site({'gold': self.live['gold']}))['restored'], ['gold'])
                self.assertNotIn('live_recovery', sp.load_state(folder))

    def test_a_collector_time_of_the_wrong_type_never_stops_the_publisher(self):
        # Codex verify of PR #241 (VERIFY-7 c): a number raised AttributeError in the daily wait check.
        now = sp.daily_boundary(sp.utc_time('2026-10-02T12:00:00+00:00')) + dt.timedelta(minutes=10)
        with mock.patch.dict('os.environ', {'GITHUB_ACTIONS': 'true'}):
            for value in (5, None, [], 'x', '0001-01-01T00:00:00+05:00'):
                state = {'attempts': {}, 'local_collector': {'status': 'connected', 'checked_at': value}}
                self.assertFalse(sp.waits_for_local_collector(state, now), value)

    def test_a_pending_rank_without_a_start_time_stays_held(self):
        # Muse review of PR #241: a missing or unreadable `since` lifted the hold at once while Silver+ was missing.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        state = sp.load_state(self.dir)
        state['live_recovery'].pop('since')
        self.assertEqual(sp.held_ranks(self.dir, state), ['silver'])
        (self.dir / 'publication.json').write_text(json.dumps(state), encoding='utf8')
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        self.assertIsNotNone(sp.utc_time(sp.load_state(self.dir)['live_recovery']['since']), 'the next pass starts the clock')

    def test_an_older_live_bundle_does_not_end_the_hold_for_a_newer_one(self):
        # Codex verify of PR #241 (VERIFY-4 d): the live site served a valid but older Silver+ bundle on the next pass;
        # restoring it dropped Silver+ from the record although the newer bundle it was pending for never came back.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        first = sp.load_state(self.dir)['live_recovery']
        older = dict(self.live, silver=dict(self.live['silver'], generated_at='2026-09-30T16:40:02-05:00'))
        # Codex review of #241 at 29927c9: the older bundle failing its checksum first must not lower the pending date.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(older, broken={'silver'}))
        self.assertEqual(sp.load_state(self.dir)['live_recovery']['pending'], {'silver': SILVER_AT})
        report = sp.restore_from_live(self.dir, SITE, fetch=live_site(older))
        self.assertIn('silver', report['rejected'])
        state = sp.load_state(self.dir)
        self.assertEqual((state['live_recovery']['pending'], state['live_recovery']['since']), ({'silver': SILVER_AT}, first['since']))
        self.assertEqual(sp.held_ranks(self.dir, state), ['silver'])
        # The newer bundle, once served again, ends it.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live))
        self.assertNotIn('live_recovery', sp.load_state(self.dir))

    def test_an_unreadable_hold_start_keeps_its_ranks_pending(self):
        # Codex verify of PR #241 (VERIFY-4 d): a saved unreadable `since` set the whole state aside, so the next
        # pass, reading a live manifest that no longer listed Silver+, forgot it was pending.
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        state = sp.load_state(self.dir)
        state['live_recovery']['since'] = 'not a time'
        (self.dir / 'publication.json').write_text(json.dumps(state), encoding='utf8')
        loaded = sp.load_state(self.dir)
        self.assertEqual(loaded['live_recovery']['pending'], {'silver': SILVER_AT})
        self.assertNotIn('since', loaded['live_recovery'])
        self.assertEqual(loaded['attempts'], state['attempts'])
        self.assertEqual(list(self.dir.glob('publication.json.invalid-*')), [])
        self.assertEqual(sp.held_ranks(self.dir, loaded), ['silver'])
        sp.restore_from_live(self.dir, SITE, fetch=live_site({'gold': self.live['gold']}))
        kept = sp.load_state(self.dir)['live_recovery']
        self.assertEqual(kept['pending'], {'silver': SILVER_AT})
        self.assertIsNotNone(sp.utc_time(kept['since']), 'the next pass starts the clock')
        # An unreadable pending record holds everything until the live manifest is read again.
        for pending in (['gold'], {'silver': 'not a time'}, {'silver': 5}):
            (self.dir / 'publication.json').write_text(json.dumps(dict(state, live_recovery={'pending': pending})), encoding='utf8')
            self.assertEqual(sp.load_state(self.dir)['live_recovery']['pending'].get('*', 'missing'), None, pending)
        # A state wrong elsewhere is still set aside, but its pending ranks are not forgotten (verify at 0376232).
        (self.dir / 'publication.json').write_text(json.dumps(dict(state, attempts=[1])), encoding='utf8')
        loaded = sp.load_state(self.dir)
        self.assertEqual((loaded['attempts'], loaded['live_recovery']['pending']), ({}, {'silver': SILVER_AT}))
        self.assertEqual(set(loaded), {'schema', 'attempts', 'live_recovery'})
        self.assertEqual(len(list(self.dir.glob('publication.json.invalid-*'))), 1)

    def test_render_site_publishes_nothing_while_a_rank_is_held(self):
        sp.restore_from_live(self.dir, SITE, fetch=live_site(self.live, broken={'silver'}))
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(sp, 'output_flag') as flag:
            manifest = sp.render_site(self.dir, out, sp.load_state(self.dir))
        self.assertEqual(manifest['deploy_held']['ranks'], ['silver'])
        flag.assert_any_call('publishable', False)
        self.assertFalse((out / 'manifest.json').exists())


if __name__ == '__main__':
    unittest.main()
