import contextlib, copy, datetime as dt, json, unittest
from unittest.mock import patch
from pathlib import Path

import predecessor_meta as m


class GradeRecheckValidationTests(unittest.TestCase):
    """Grade rechecks (27 Sep 2026 and every scheduled pass since): a rechecked tier carries a zoned date after the
    review and after its sample."""

    def setUp(self):
        self.packet = json.loads((Path(m.__file__).parent / 'reviewed_guidance.json').read_text(encoding='utf8'))
        self.committed = copy.deepcopy(self.packet)
        self.entries = self.packet['guidance']['meta_review']['entries']
        # A full strategy review (1.17.2, 17 Oct 2026) clears the earlier rechecks; until a scheduled pass rechecks a
        # grade again, the rules are exercised on a moved grade added here, a day after the review and its sample.
        if not any(e.get('previous_tier') for e in self.entries):
            entry = self.entries[0]
            when = max(dt.datetime.fromisoformat(v) for v in (self.packet['guidance']['meta_review']['reviewed_at'], entry['evidence']['fetched_at']))
            entry.update(rechecked_at=(when + dt.timedelta(days=1)).isoformat(), previous_tier='C' if entry['tier'] != 'C' else 'B')
        self.moved = next(e for e in self.entries if e.get('previous_tier'))
        self.plain = next(e for e in self.entries if 'rechecked_at' not in e)

    def test_committed_packet_is_valid(self):
        m.validate_guidance_packet(self.committed, None)
        m.validate_guidance_packet(self.packet, None)
        self.assertTrue(any('rechecked_at' in e for e in self.entries))

    def rejects(self, entry, change, message):
        change(entry)
        with self.assertRaisesRegex(ValueError, message):
            m.validate_guidance_packet(self.packet, None)

    def test_previous_grade_needs_a_recheck(self):
        self.rejects(self.plain, lambda e: e.update(previous_tier='C' if e['tier'] != 'C' else 'B'), 'previous grade')

    def test_previous_grade_must_differ(self):
        self.rejects(self.moved, lambda e: e.update(previous_tier=e['tier']), 'previous grade')

    def test_previous_grade_must_be_a_grade(self):
        self.rejects(self.moved, lambda e: e.update(previous_tier='D'), 'previous grade')

    def test_recheck_must_follow_the_review(self):
        self.rejects(self.moved, lambda e: e.update(rechecked_at='2026-09-23T12:00:00-05:00'), 'recheck')

    def test_recheck_needs_a_zone(self):
        self.rejects(self.moved, lambda e: e.update(rechecked_at='2026-09-27T12:00:00'), 'recheck')

    def test_recheck_cannot_predate_its_sample(self):
        # Every rechecked entry, against its own recheck date: a sample collected after the recheck is rejected.
        for entry in [e for e in self.entries if 'rechecked_at' in e]:
            with self.subTest(entry='%s/%s' % (entry['slug'], entry['role'])):
                packet = copy.deepcopy(self.packet)
                target = next(e for e in packet['guidance']['meta_review']['entries'] if (e['slug'], e['role']) == (entry['slug'], entry['role']))
                later = dt.datetime.fromisoformat(entry['rechecked_at']) + dt.timedelta(days=1)
                target['evidence']['fetched_at'] = later.isoformat()
                with self.assertRaisesRegex(ValueError, 'recheck'):
                    m.validate_guidance_packet(packet, None)

    def test_recheck_may_follow_its_sample_on_the_same_day(self):
        # The boundary: a sample collected exactly at the recheck time is allowed.
        packet = copy.deepcopy(self.packet)
        target = next(e for e in packet['guidance']['meta_review']['entries'] if e.get('previous_tier'))
        target['evidence']['fetched_at'] = target['rechecked_at']
        m.validate_guidance_packet(packet, None)

    def test_new_hero_tier_may_use_the_supplement_plan(self):
        # Valmont's reviewed midlane plan lives in patch-1.17.json, not in the packet's builds.
        self.assertFalse(any(b['slug'] == 'valmont' for b in self.packet['guidance']['builds']))
        self.assertTrue(any(e['slug'] == 'valmont' and e['role'] == 'midlane' for e in self.entries))
        m.validate_guidance_packet(self.packet, None)
        self.entries.append({**copy.deepcopy(next(e for e in self.entries if e['slug'] == 'valmont')), 'role': 'jungle'})
        with self.assertRaisesRegex(ValueError, 'Unknown or duplicate'):
            m.validate_guidance_packet(self.packet, None)

    def test_supplement_tier_is_inert_where_the_supplement_hero_is_absent(self):
        # Before 1.17 is verified, patch_support adds no Valmont; his tier must not invalidate the packet.
        slugs = {e['slug'] for e in self.entries} | {p['slug'] for p in self.packet['guidance']['builds']}
        heroes = {s: {'abilities': [{'key': k} for k in ('LMB', 'RMB', 'Q', 'E', 'R', 'Passive')]} for s in slugs if s != 'valmont'}
        # Faith (official additions) carries the official kit source her counterplay cites.
        entry = next(e for e in m.patch_support.load_additions()['additions'] if 'faith' in e['heroes'])
        heroes['faith']['official_kit'] = {'source': self.packet['guidance']['strategic_review']['heroes']['faith']['source'],
                                           'patch': entry['patch'], 'fingerprint': entry['fingerprint']}
        m.validate_guidance_packet(self.packet, {'heroes': heroes})

    def faith_bundle(self):
        slugs = {e['slug'] for e in self.entries} | {p['slug'] for p in self.packet['guidance']['builds']}
        entry = next(e for e in m.patch_support.load_additions()['additions'] if 'faith' in e['heroes'])
        return {'heroes': {s: {'abilities': [{'key': k} for k in ('LMB', 'RMB', 'Q', 'E', 'R', 'Passive')]} for s in slugs if s != 'valmont'},
                'official': {'articles': [{'version': entry['patch'], 'fingerprint': entry['fingerprint']}]}}

    def test_official_kit_counterplay_holds_once_a_source_lists_the_hero(self):
        # 24 Dec 2026: Statz listed Faith on 23 Dec, so the roster no longer records her official kit; the additions
        # file still names the official source her counterplay cites.
        m.validate_guidance_packet(self.packet, self.faith_bundle())

    def test_official_kit_counterplay_must_cite_that_exact_official_source(self):
        faith = self.packet['guidance']['strategic_review']['heroes']['faith']
        for source in (faith['source'].replace('1.19', '1.18'), 'https://statz.gg/predecessor/heroes/faith/build/support/gold'):
            faith['source'] = source
            with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                m.validate_guidance_packet(self.packet, self.faith_bundle())
            with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                m.validate_guidance_packet(self.packet, None)

    def test_official_kit_fallback_needs_the_entry_patch_and_its_recorded_fingerprint(self):
        # Muse review of PR 281: the additions-file fallback holds only for an entry of the packet's or build pass's patch
        # that records the article fingerprint it was copied from.
        additions = copy.deepcopy(m.patch_support.load_additions())
        for e in additions['additions']: e['patch'] = '1.17'
        with patch.object(m.patch_support, 'load_additions', return_value=additions):
            for bundle in (None, self.faith_bundle()):
                with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                    m.validate_guidance_packet(self.packet, bundle)
        additions = copy.deepcopy(m.patch_support.load_additions())
        for e in additions['additions']: e['fingerprint'] = None
        with patch.object(m.patch_support, 'load_additions', return_value=additions):
            with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                m.validate_guidance_packet(self.packet, self.faith_bundle())

    def test_failed_or_changed_official_check_never_invalidates_the_packet(self):
        # Codex VERIFY-5 on PR 281: the 0a4f7ed check read the bundle's official articles, so a collection whose official
        # check failed, or whose 1.19 article fingerprint changed, raised on Faith's counterplay and failed the rank, which
        # main accepted. The fingerprint is now checked against the repository's additions record; whether the article
        # is current stays with the engine's readiness checks.
        for official in ({'status': 'failed', 'articles': []}, {'status': 'failed'}, {},
                         {'status': 'verified', 'articles': [{'version': '1.19', 'status': 'live', 'fingerprint': 'f' * 64}]},
                         {'articles': [{'version': '1.19', 'status': 'release date unverified', 'fingerprint': 'e' * 64}]}):
            bundle = self.faith_bundle(); bundle['official'] = official
            with self.subTest(official=official):
                m.validate_guidance_packet(self.packet, bundle)
                entry = next(e for e in m.patch_support.load_additions()['additions'] if 'faith' in e['heroes'])
                bundle['heroes']['faith']['official_kit'] = dict(entry['heroes']['faith']['official_kit'], patch=entry['patch'], fingerprint=entry['fingerprint'])
                m.validate_guidance_packet(self.packet, bundle)

    def test_rank_without_faith_still_validates(self):
        # Codex VERIFY-6 on PR 281: a rank whose roster lacks Faith (official check failed, live patch before 1.19, or no
        # prepare step) raised on her counterplay and capability review, so enrich_bundle failed the rank; main accepted it.
        bundle = self.faith_bundle(); bundle['heroes'].pop('faith', None)
        for official in ({'status': 'failed'}, {'status': 'verified', 'live': {'version': '1.18.2'}}, {}):
            with self.subTest(official=official):
                m.validate_guidance_packet(self.packet, dict(bundle, official=official))
        self.assertNotIn('faith', bundle['heroes'])  # validation never adds her to the caller's bundle

    def test_additions_kit_is_used_as_written(self):
        # Codex VERIFY-6: the fallback replaced the kit's own fingerprint with the entry's, so a kit with a mismatched or
        # missing fingerprint or patch passed; and a roster kit without a source skipped the roster check.
        for change in ({'fingerprint': '0' * 64}, {'fingerprint': None}, {'patch': '1.18.2'}):
            additions = copy.deepcopy(m.patch_support.load_additions())
            for e in additions['additions']:
                if 'faith' in e['heroes']: e['heroes']['faith']['official_kit'].update(change)
            with self.subTest(change=change), patch.object(m.patch_support, 'load_additions', return_value=additions):
                with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                    m.validate_guidance_packet(self.packet, self.faith_bundle())
        bad = self.faith_bundle(); bad['heroes']['faith']['official_kit'] = {'patch': '1.19', 'fingerprint': '0' * 64}
        with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
            m.validate_guidance_packet(self.packet, bad)

    def test_official_kit_needs_the_recorded_article_url(self):
        # Codex VERIFY-7 on eb85103: a kit with the recorded fingerprint but another patch-notes URL passed the prefix check.
        entry = next(e for e in m.patch_support.load_additions()['additions'] if 'faith' in e['heroes'])
        kit = dict(entry['heroes']['faith']['official_kit'], patch=entry['patch'], fingerprint=entry['fingerprint'])
        other = kit['source'].rstrip('/') + '-other'
        faith = self.packet['guidance']['strategic_review']['heroes']['faith']
        bad = self.faith_bundle(); bad['heroes']['faith']['official_kit'] = dict(kit, source=other); faith['source'] = other
        with self.assertRaisesRegex(ValueError, 'Counterplay needs'):
            m.validate_guidance_packet(self.packet, bad)

    def test_malformed_input_is_rejected_not_crashed(self):
        # Codex VERIFY-7: malformed kits, heroes, additions and entries raised TypeError/AttributeError instead of ValueError.
        cases = []
        b = self.faith_bundle(); b['heroes']['faith']['official_kit'] = 'not a kit'; cases.append(('string kit', self.packet, b, None))
        b = self.faith_bundle(); b['heroes'] = []; cases.append(('heroes list', self.packet, b, None))
        cases.append(('additions string', self.packet, self.faith_bundle(), {'additions': 'x'}))
        cases.append(('additions list', self.packet, self.faith_bundle(), ['x']))
        p = copy.deepcopy(self.packet); p['guidance']['meta_review']['entries'][0] = 'x'; cases.append(('entry string', p, None, None))
        p = copy.deepcopy(self.packet); p['guidance']['meta_review']['entries'][0]['evidence'] = None; cases.append(('evidence null', p, None, None))
        p = copy.deepcopy(self.packet); p['guidance']['meta_review']['tier_definitions'] = ['S', 'A', 'B', 'C']; cases.append(('tier list', p, None, None))
        p = copy.deepcopy(self.packet); p['guidance']['builds'][0] = None; cases.append(('plan null', p, None, None))
        for name, packet, bundle, additions in cases:
            with self.subTest(case=name):
                ctx = patch.object(m.patch_support, 'load_additions', return_value=additions) if additions is not None else contextlib.nullcontext()
                with ctx, self.assertRaises(ValueError):
                    m.validate_guidance_packet(packet, bundle)

    def test_statz_grade_needs_its_sample_label(self):
        # Codex VERIFY-7: a Statz-backed grade without evidence.patch was accepted, and the dialog then dropped the label.
        self.rejects(self.plain, lambda e: e['evidence'].pop('patch'), 'reference sample label')

    def test_dates_must_be_zoned_iso_and_not_after_the_review(self):
        # Codex VERIFY-7: '2026-12-23', 'yesterday' and fetch dates after the review were accepted; the engine's lenient
        # Date.parse could then activate a grade on them.
        for value in ('2026-12-23', 'yesterday', '2026-13-40T00:00:00Z', '2026-12-23T12:00:00', 20261223, 'Dec 23 2026 12:00 UTC'):
            with self.subTest(fetched_at=value):
                self.setUp(); self.rejects(self.plain, lambda e: e['evidence'].update(fetched_at=value), 'fetch date|source and fetch date|Malformed')
        self.setUp(); self.rejects(self.plain, lambda e: e['evidence'].update(fetched_at='2027-01-30T00:00:00+00:00'), 'fetched after the review')
        for where in ('meta', 'packet', 'strategy'):
            with self.subTest(reviewed_at=where):
                self.setUp(); g = self.packet['guidance']
                target = {'meta': g['meta_review'], 'packet': self.packet, 'strategy': g['strategic_review']}[where]
                target['reviewed_at'] = '24 Dec 2026'
                with self.assertRaises(ValueError):
                    m.validate_guidance_packet(self.packet, None)

    def test_roster_official_kit_needs_its_patch_and_verified_fingerprint(self):
        # Codex VERIFY-4 on PR 281: a kit the bundle's roster records (the 21 Dec form, before Statz listed Faith) gets the
        # same patch and recorded-fingerprint check as the additions-file fallback.
        entry = next(e for e in m.patch_support.load_additions()['additions'] if 'faith' in e['heroes'])
        kit = dict(entry['heroes']['faith']['official_kit'], patch=entry['patch'], fingerprint=entry['fingerprint'])
        good = self.faith_bundle(); good['heroes']['faith']['official_kit'] = kit
        m.validate_guidance_packet(self.packet, good)
        for change in ({'fingerprint': '0' * 64}, {'fingerprint': None}, {'patch': '1.17'}):
            bad = self.faith_bundle(); bad['heroes']['faith']['official_kit'] = dict(kit, **change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'Counterplay needs'):
                m.validate_guidance_packet(self.packet, bad)

    def test_reference_sample_label_must_be_the_review_or_sample_patch(self):
        for label in ('1.17', '', 119):
            packet = copy.deepcopy(self.packet)
            packet['guidance']['meta_review']['entries'][0]['evidence']['patch'] = label
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, 'reference sample label'):
                m.validate_guidance_packet(packet, None)

    def test_recheck_must_be_a_date(self):
        self.rejects(self.moved, lambda e: e.update(rechecked_at=20260927), 'recheck')


if __name__ == '__main__':
    unittest.main()


class StatzSampleReviewTests(unittest.TestCase):
    """20 Dec 2026 (owner's decision): a meta review may be authored against Statz's rank sample while Pred.gg cannot be
    read. Its reference samples must then cite Statz hero pages, and a Pred.gg review must still cite Pred.gg."""

    def setUp(self):
        self.packet = json.loads((Path(m.__file__).parent / 'reviewed_guidance.json').read_text(encoding='utf8'))
        self.meta = self.packet['guidance']['meta_review']

    def statz(self):
        self.meta['sample_source'] = 'statz'
        for e in self.meta['entries']:
            e['evidence']['url'] = 'https://statz.gg/predecessor/heroes/%s/build/%s/gold' % (e['slug'], e['role'])

    def pred(self):
        # The plain (non-interim) form: graded on the packet's own patch.
        self.meta.pop('sample_patch', None); self.meta['patch'] = self.packet['patch']
        # Each grade records the label of the sample it was judged on (required on a Statz review since VERIFY-7).
        for e in self.meta['entries']: e['evidence']['patch'] = self.packet['patch']

    def test_missing_patch_identities_are_rejected_without_a_build_pass(self):
        # PR 281 verification: with no build pass, a missing patch must not match Python None.
        g = self.packet['guidance']
        q = {k: self.packet[k] for k in ('patch', 'reviewed_at', 'article_fingerprints')}
        with self.assertRaisesRegex(ValueError, 'Capability review requires patch'):
            m.validate_guidance_packet(dict(q, guidance={'capability_reviews': [dict(g['capability_reviews'][0], patch=None)]}), None)
        row = g['meta_review']['entries'][0]
        plan = next(copy.deepcopy(x) for x in g['builds'] if (x['slug'], x['role']) == (row['slug'], row['role']))
        plan['patch'] = self.packet['patch']; plan.pop('patch_review')
        meta = dict(g['meta_review'], entries=[row], patch=None)
        for case in ('null', 'missing'):
            if case == 'missing': del meta['patch']
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'interim meta review'):
                m.validate_guidance_packet(dict(q, guidance={'meta_review': meta, 'builds': [plan]}), None)
        with self.assertRaisesRegex(ValueError, 'exact patch'):
            m.validate_guidance_packet(dict(q, guidance={'meta_review': 'not an object'}), None)

    def test_statz_review_citing_statz_is_valid(self):
        self.statz()
        m.validate_guidance_packet(self.packet, None)
        self.pred()
        m.validate_guidance_packet(self.packet, None)

    def test_statz_review_citing_pred_is_rejected(self):
        self.meta['sample_source'] = 'statz'
        for e in self.meta['entries']:
            e['evidence']['url'] = 'https://pred.gg/heroes?role=%s' % e['role'].upper()
        with self.assertRaisesRegex(ValueError, 'source and fetch date'):
            m.validate_guidance_packet(self.packet, None)

    def test_pred_review_citing_statz_is_rejected(self):
        self.statz(); self.pred(); del self.meta['sample_source']
        with self.assertRaisesRegex(ValueError, 'source and fetch date'):
            m.validate_guidance_packet(self.packet, None)

    # 21 Dec 2026 (owner's decision): the committed review is an interim one, grading the build pass's patch (1.19) on
    # Statz's sample still labelled the packet's patch (1.18). Only that exact form is accepted.
    def test_committed_review_is_the_interim_form(self):
        self.assertEqual((self.meta['sample_source'], self.meta['sample_patch'], self.meta['patch']), ('statz', self.packet['patch'], self.packet['guidance']['build_patch_review']['patch']))

    def test_interim_review_needs_statz_and_the_exact_patches(self):
        for change in (lambda: self.meta.pop('sample_source'), lambda: self.meta.update(sample_patch='1.17.2'),
                       lambda: self.meta.update(patch='1.20'), lambda: self.meta.update(patch=self.packet['patch'])):
            self.setUp(); change()
            with self.subTest(), self.assertRaisesRegex(ValueError, 'interim meta review'):
                m.validate_guidance_packet(self.packet, None)

    def test_interim_patch_is_rejected_without_a_sample_patch(self):
        self.meta.pop('sample_patch')
        with self.assertRaisesRegex(ValueError, 'exact patch'):
            m.validate_guidance_packet(self.packet, None)

    def test_unknown_sample_source_is_rejected(self):
        self.meta['sample_source'] = 'omeda'
        with self.assertRaisesRegex(ValueError, 'sample source'):
            m.validate_guidance_packet(self.packet, None)
