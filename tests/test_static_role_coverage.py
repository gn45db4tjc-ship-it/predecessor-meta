"""Role review validation and source replay. Observations in fixtures are synthetic."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import static_publish as p
from test_static_independent_sources import partial


class RoleReviewTests(unittest.TestCase):
    def setUp(self):
        self.packet=json.loads((p.base.TOOL_DIR/'reviewed_guidance.json').read_text(encoding='utf8'))

    def test_authored_packet_valid_and_covers_93_unique_roles(self):
        p.base.validate_guidance_packet(self.packet,None)
        plans=self.packet['guidance']['builds']
        # 1.18 build pass (owner's 28 Oct decision): four experimental plans retired, Wraith Support promoted.
        # 1.18 strategy review (8 Nov): Kaelen Jungle added. 21 Dec low-data review: Faith Support, Kaelen Support,
        # Kaelen Offlane and Zinx Midlane added; after the PR 281 verification, every other offered hero and role (Morigesh
        # Offlane, Yin Carry and nine experimental plans; Baron Valmont Offlane joins the supplement). 24 Dec: the first 1.19
        # collection offered five more pairs (Skylar Midlane, TwinBlast Midlane, Grux Support, Mourn Offlane, Faith Midlane).
        # 27 Dec: Faith Carry, first offered in the 26 Dec collection.
        self.assertEqual(len({(r['slug'],r['role']) for r in plans}),114)
        self.assertEqual(sum(bool(r.get('experimental_role')) for r in plans),17)

    def test_every_hero_and_role_a_rank_offers_has_a_reviewed_plan(self):
        # Owner's standing instruction of 21 Dec 2026 (STRATEGY-REVIEW-POLICY.md): every offered hero and role has a reviewed
        # plan. The fixture lists the pairs each rank offered (engine roles) in the 21 Dec 2026 18:19 UTC publication; the
        # dated supplement's plans (Baron Valmont) count only when they are on the build pass's patch, as the engine applies
        # them. PR 281 verification found 12 pairs missing before this check; the 23 Dec 2026 collection (the first Statz
        # labels 1.19) offered five more, and the 26 Dec 2026 one Faith Carry.
        supplement=json.loads((p.base.TOOL_DIR/'patch-1.17.json').read_text(encoding='utf8'))
        build_patch=self.packet['guidance']['build_patch_review']['patch']
        planned={r['slug']+'/'+r['role'] for r in self.packet['guidance']['builds']}
        planned|={r['slug']+'/'+r['role'] for r in supplement['plans'] if r.get('patch')==build_patch}
        for name in ('offered-roles-2026-12-21.json','offered-roles-2026-12-23.json','offered-roles-2026-12-26.json'):
            offered=json.loads((Path(__file__).parent/'fixtures'/name).read_text(encoding='utf8'))
            for rank,pairs in offered['ranks'].items():
                with self.subTest(fixture=name,rank=rank):self.assertEqual(sorted(set(pairs)-planned),[])

    def test_missing_purchase_or_loadout_precondition_rejected(self):
        for field in ('items','perks','abilities'):
            packet=copy.deepcopy(self.packet);packet['guidance']['builds'][-1]['source_preconditions'][field]={}
            with self.subTest(field=field),self.assertRaises(ValueError):p.base.validate_guidance_packet(packet,None)

    def test_experimental_automatic_policy_rejected(self):
        self.packet['guidance']['builds'][-1]['auto_recommend']=True
        with self.assertRaises(ValueError):p.base.validate_guidance_packet(self.packet,None)

    def test_missing_or_invalid_sample_never_becomes_zero(self):
        for sample in (None,True,-1,1.5):
            packet=copy.deepcopy(self.packet);packet['guidance']['builds'][-1]['review_evidence']['playedGames']=sample
            with self.subTest(sample=sample),self.assertRaises(ValueError):p.base.validate_guidance_packet(packet,None)

    def test_changed_source_is_not_mistaken_for_a_malformed_review_packet(self):
        self.packet['guidance']['builds'][-1]['source_preconditions']['perks']['Masterful Mimicry']='Previously reviewed text'
        p.base.validate_guidance_packet(self.packet,None) # Runtime compares exact source values.

    def test_partial_replay_preserves_dates_and_source_status(self):
        b=partial();b.update(tool_version='older',guidance={'builds':[]})
        b['pred_game_data']['heroes']={'unit-test-fixture':{}}
        original=copy.deepcopy(b)
        def enrich(out,official):out['guidance']={'builds':['review fixture']}
        with patch.object(p.base,'enrich_bundle',side_effect=enrich),patch.object(p.base,'apply_pred_game_data'):
            r=p.base.review_saved_sources(b)
        self.assertEqual(b,original)
        for key in ('generated_at','sources','tier_list','errors'):self.assertEqual(r[key],b[key])
        self.assertEqual(r['guidance']['builds'],['review fixture'])
        self.assertIs(p.base.review_saved_sources(r),r)

    def test_no_audit_trail_or_unpublishable_source_skips_replay(self):
        for b in (partial(),dict(partial(),tier_list=[]),dict(partial(),pred_game_data=None)):
            with patch.object(p.base,'enrich_bundle') as enrich:
                self.assertIs(p.base.review_saved_sources(b),b);enrich.assert_not_called()

    def test_static_replay_persists_once_without_relabelling_source_collection(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);b=partial();b.update(tool_version='older')
            p.retain_publication(b,root)
            def review(bundle):
                if bundle.get('tool_version')==p.base.VERSION:return bundle
                r=copy.deepcopy(bundle);r.update(tool_version=p.base.VERSION,guidance={'builds':['fixture']});return r
            with patch.object(p.base,'review_saved_sources',side_effect=review),patch.object(p,'CONFIG',dict(p.CONFIG,brackets=['gold'])):
                first=p.render_site(root,root/'site',{});second=p.render_site(root,root/'site',{})
            self.assertEqual(first['cohorts']['gold']['sha256'],second['cohorts']['gold']['sha256'])
            self.assertEqual(p.load_publication(root,'gold')['generated_at'],b['generated_at'])
            self.assertEqual(p.load_publication(root,'gold')['sources'],b['sources'])


class NewlyOfferedPlanTests(unittest.TestCase):
    """24 Dec 2026 (Muse and Codex reviews of PR 281): the five plans for pairs the 23 Dec collection newly offered,
    and Faith Carry from the 26 Dec one, stay experimental, and every packet plan's preconditions equal the Gold+ source text of that collection."""
    NEW=(('skylar','midlane'),('twinblast','midlane'),('grux','support'),('mourn','offlane'),('faith','midlane'),('faith','carry'))

    def setUp(self):
        self.packet=json.loads((p.base.TOOL_DIR/'reviewed_guidance.json').read_text(encoding='utf8'))
        self.plans={(r['slug'],r['role']):r for r in self.packet['guidance']['builds']}

    def test_newly_offered_pairs_are_experimental_manual_plans(self):
        for key in self.NEW:
            with self.subTest(plan=key):
                r=self.plans[key]
                self.assertIs(r['experimental_role'],True);self.assertIs(r['auto_recommend'],False)
                self.assertEqual(r['role_confidence'],'Experimental role; manual planning')
                self.assertEqual(r['patch'],'1.19');self.assertEqual(r['patch_review']['result'],'changed')
                self.assertNotIn('previous_review',r)

    def test_preconditions_match_the_23_dec_gold_source_text(self):
        # Muse review of 0a4f7ed: perks and the supplement's plans are checked too. An augment no source lists yet (absent
        # from the fixture) is skipped, as the engine skips a precondition whose source field is missing.
        import gzip
        src=json.loads(gzip.decompress((Path(__file__).parent/'fixtures'/'gold-source-text-2026-12-23.json.gz').read_bytes()))
        self.assertEqual(src['patch'],'1.19')
        supplement=json.loads((p.base.TOOL_DIR/'patch-1.17.json').read_text(encoding='utf8'))['plans']
        build_patch=self.packet['guidance']['build_patch_review']['patch']
        plans=list(self.plans.items())+[((r['slug'],r['role'],'supplement'),r) for r in supplement if r.get('patch')==build_patch]
        self.assertEqual(len(plans),len(self.plans)+2)
        checked=0
        for key,r in plans:
            pre=r['source_preconditions']
            with self.subTest(plan=key):
                for k,text in pre['abilities'].items():self.assertEqual(text,src['abilities'][r['slug']][k],(key,k))
                for name,fields in pre['items'].items():
                    for field,value in fields.items():self.assertEqual(value,src['items'][name][field],(key,name,field))
                for name,text in pre.get('perks',{}).items():
                    if name in src['perks']:self.assertEqual(text,src['perks'][name],(key,name));checked+=1
        self.assertGreater(checked,400)

    def test_faith_carry_matches_every_rank_that_lists_faith(self):
        # Muse review of PR 288: the plan must activate on Bronze+ to Master+, so its exact text is compared with each of those
        # ranks' own collection.
        src=json.loads((Path(__file__).parent/'fixtures'/'faith-carry-source-text-2026-12-27.json').read_text(encoding='utf8'))
        self.assertEqual(sorted(src['ranks']),['bronze','diamond','gold','master','platinum','silver'])
        plan=self.plans['faith','carry'];pre=plan['source_preconditions']
        self.assertEqual(plan['patch'],src['patch'])
        for rank,row in src['ranks'].items():
            text=src['texts'][row['text']]
            with self.subTest(rank=rank):
                self.assertEqual(text['abilities'],pre['abilities']);self.assertEqual(text['items'],pre['items'])
                self.assertEqual(text['perks'],pre['perks'])
                self.assertTrue(all(i['completed_item'] for n,i in text['items'].items() if n in plan['core']+plan['finish']))

    def test_capability_reviews_on_1_19_match_the_23_dec_gold_text(self):
        # Codex VERIFY-6 on afbc7ff: Kaelen's and Faith's capability reviews pinned older text, so they never activated.
        # Every review on 1.19 must pin the 23 Dec Gold+ ability and augment text (an augment Gold+ lacks is skipped there).
        import gzip
        src=json.loads(gzip.decompress((Path(__file__).parent/'fixtures'/'gold-source-text-2026-12-23.json.gz').read_bytes()))
        reviews=[r for r in self.packet['guidance']['capability_reviews'] if r['patch']=='1.19']
        self.assertTrue({('kaelen','Neverending Chase'),('kaelen','Last Winter'),('faith','Libellus')}<={(r['slug'],r['augment']) for r in reviews})
        for r in reviews:
            with self.subTest(review=(r['slug'],r['augment'])):
                self.assertEqual(r['ability_text'],src['abilities'][r['slug']][r['ability_key']])
                if r['augment'] in src['perks']:self.assertEqual(r['augment_description'],src['perks'][r['augment']])

    def test_faith_midlane_levels_binding_verse_first(self):
        r=self.plans['faith','midlane']
        self.assertIn('rank Binding Verse first',r['why'])
        self.assertEqual(r['skill_priority'][0],'Primary') # skill_guide.js: Primary is Q, Binding Verse.
